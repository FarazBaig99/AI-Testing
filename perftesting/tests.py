from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from apitesting.models import Environment
from projects.models import Project

from . import metrics
from .models import PerfScenario, PerfTarget, PerfTargetHistory, PerfWorkload


class MetricsTests(TestCase):
    def test_evaluate_directions(self):
        self.assertTrue(metrics.evaluate('p95_ms', 1400, 1500))          # latency: at most
        self.assertFalse(metrics.evaluate('p95_ms', 1600, 1500))
        self.assertTrue(metrics.evaluate('throughput_rps', 120, 100))    # throughput: at least
        self.assertFalse(metrics.evaluate('throughput_rps', 80, 100))

    def test_nothing_measured_is_not_evaluated_never_passed(self):
        self.assertIsNone(metrics.evaluate('p95_ms', None, 1500))
        self.assertIsNone(metrics.evaluate('error_rate_pct', None, 1))


class Base(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('perf', password='x')
        self.client.force_login(self.user)
        self.project = Project.objects.create(name='P', key='PRF')
        self.env = Environment.objects.create(project=self.project, name='SIT')

    def target_post(self, **kw):
        data = {'project': self.project.pk, 'level': 'SLA', 'scope': 'Project', 'metric': 'p95_ms', 'value': '1500'}
        data.update(kw)
        return self.client.post(reverse('perf_target_save'), data, follow=True)

    def workload_post(self, **kw):
        data = {'project': self.project.pk, 'name': 'Peak', 'model_type': 'concurrent', 'users': '500', 'pattern': 'gradual',
                'ramp_up_min': '5', 'steady_min': '20', 'ramp_down_min': '5', 'think_min_s': '2', 'think_max_s': '5',
                'mix_name': ['Login', 'Search', 'Create'], 'mix_percent': ['40', '35', '25'],
                'mix_transaction': ['POST /login', 'GET /gha', '']}
        data.update(kw)
        return self.client.post(reverse('perf_workload_save'), data, follow=True)


class DashboardTests(Base):
    def test_requires_login(self):
        self.client.logout()
        for name in ('perf_dashboard', 'perf_targets', 'perf_workloads'):
            self.assertEqual(self.client.get(reverse(name)).status_code, 302)

    def test_dashboard_never_shows_zero_or_passed_without_data(self):
        page = self.client.get(reverse('perf_dashboard') + f'?project={self.project.pk}')
        self.assertContains(page, 'Not available')
        self.assertContains(page, 'No performance test has run yet')
        html = page.content.decode()
        self.assertEqual(html.count('class="v">Not available'), 12)                  # every KPI value says so
        self.assertNotIn('class="v">0<', html.split('Key indicators')[1])            # no zero shown as if measured
        self.assertNotIn('>Passed<', html)

    def test_lifecycle_reflects_real_progress_and_never_fakes_later_steps(self):
        from .views import readiness
        steps = {text: state for text, state, _ in readiness(self.project)}
        self.assertEqual(steps['Define performance requirements'], 'todo')
        self.assertEqual(steps['Design workload model'], 'todo')
        self.assertEqual(steps['Select project and environment'], 'done')              # the SIT environment exists
        self.assertEqual(steps['Execute performance test'], 'later')
        self.target_post()
        PerfTarget.objects.update(status='Approved')
        self.workload_post()
        steps = {text: state for text, state, _ in readiness(self.project)}
        self.assertEqual(steps['Define performance requirements'], 'done')
        self.assertEqual(steps['Design workload model'], 'done')
        self.assertEqual(steps['Execute performance test'], 'later')                   # still not built

    def test_sidebar_goes_to_the_new_dashboard(self):
        from projects.menu import MENU
        item = next(i for s in MENU for i in s['items'] if i['slug'] == 'performance')
        self.assertEqual(item['url_name'], 'perf_dashboard')


class TargetTests(Base):
    def test_add_target_is_a_draft_with_history(self):
        self.target_post(note='Agreed with ACS owner')
        t = PerfTarget.objects.get()
        self.assertEqual((t.status, t.version, t.operator, str(t.value)), ('Draft', 1, 'le', '1500.000'))
        self.assertEqual(t.history.get().action, 'created')

    def test_throughput_targets_use_at_least(self):
        self.target_post(metric='throughput_rps', value='100')
        self.assertEqual(PerfTarget.objects.get().operator, 'ge')

    def test_invalid_targets_are_refused(self):
        self.target_post(metric='nonsense')
        self.target_post(value='abc')
        self.target_post(value='0')
        self.target_post(metric='error_rate_pct', value='150')                         # a percentage cannot exceed 100
        self.target_post(scope='Endpoint')                                             # an endpoint target must name the endpoint
        self.target_post(level='XLA')
        self.assertEqual(PerfTarget.objects.count(), 0)

    def test_endpoint_target_keeps_its_endpoint_project_target_drops_it(self):
        self.target_post(scope='Endpoint', endpoint='POST /api/v1/gha', value='800')
        self.target_post(scope='Project', endpoint='ignored', metric='avg_ms', value='500')
        got = {t.metric: t.endpoint for t in PerfTarget.objects.all()}
        self.assertEqual(got, {'p95_ms': 'POST /api/v1/gha', 'avg_ms': ''})

    def test_environment_must_belong_to_the_project(self):
        other = Project.objects.create(name='O', key='OTH')
        foreign = Environment.objects.create(project=other, name='QA')
        self.target_post(environment=foreign.pk)
        self.assertIsNone(PerfTarget.objects.get().environment)
        self.target_post(environment=self.env.pk, metric='avg_ms', value='500')
        self.assertEqual(PerfTarget.objects.get(metric='avg_ms').environment, self.env)

    def test_approve_records_who_and_when(self):
        self.target_post()
        t = PerfTarget.objects.get()
        self.client.post(reverse('perf_target_approve', args=[t.pk]))
        t.refresh_from_db()
        self.assertEqual((t.status, t.approved_by), ('Approved', self.user))
        self.assertIsNotNone(t.approved_at)
        self.assertEqual([h.action for h in t.history.order_by('id')], ['created', 'approved'])

    def test_editing_an_approved_target_makes_a_new_draft_version(self):
        self.target_post()
        t = PerfTarget.objects.get()
        self.client.post(reverse('perf_target_approve', args=[t.pk]))
        self.target_post(id=t.pk, value='1200')
        t.refresh_from_db()
        self.assertEqual((t.status, t.version, str(t.value)), ('Draft', 2, '1200.000'))
        self.assertIsNone(t.approved_by)
        self.assertEqual(t.history.first().version, 2)

    def test_saving_without_change_does_nothing(self):
        self.target_post()
        t = PerfTarget.objects.get()
        self.target_post(id=t.pk)
        self.assertEqual(PerfTargetHistory.objects.filter(target=t).count(), 1)
        self.assertEqual(PerfTarget.objects.get().version, 1)

    def test_delete(self):
        self.target_post()
        t = PerfTarget.objects.get()
        self.client.post(reverse('perf_target_delete', args=[t.pk]))
        self.assertEqual(PerfTarget.objects.count(), 0)

    def test_page_lists_targets_with_status(self):
        self.target_post()
        page = self.client.get(reverse('perf_targets') + f'?project={self.project.pk}')
        self.assertContains(page, 'P95 response time')
        self.assertContains(page, 'Draft')
        self.assertContains(page, '≤')


class WorkloadTests(Base):
    def test_create_workload_keeps_the_mix(self):
        self.workload_post()
        w = PerfWorkload.objects.get()
        self.assertEqual((w.users, w.model_type, w.total_minutes), (500, 'concurrent', 30))
        self.assertEqual([(m['name'], m['percent']) for m in w.mix], [('Login', 40.0), ('Search', 35.0), ('Create', 25.0)])
        self.assertEqual(w.mix[1]['transaction'], 'GET /gha')

    def test_mix_must_add_up_to_100(self):
        r = self.workload_post(mix_percent=['40', '35', '20'])
        self.assertContains(r, 'adds up to 95')
        self.assertEqual(PerfWorkload.objects.count(), 0)

    def test_empty_mix_rows_are_ignored_but_a_row_needs_a_name(self):
        self.workload_post(mix_name=['Login', ''], mix_percent=['100', ''], mix_transaction=['', ''])
        self.assertEqual(len(PerfWorkload.objects.get().mix), 1)
        r = self.workload_post(name='Two', mix_name=['Login', ''], mix_percent=['50', '50'], mix_transaction=['', ''])
        self.assertContains(r, 'needs a name')
        self.assertEqual(PerfWorkload.objects.count(), 1)

    def test_validation_of_numbers(self):
        for bad in ({'users': '0'}, {'users': 'x'}, {'users': '1.5'}, {'steady_min': '0'}, {'think_min_s': '9', 'think_max_s': '2'},
                    {'pattern': 'zigzag'}, {'model_type': 'nope'}, {'name': ' '}):
            self.workload_post(**bad)
        self.assertEqual(PerfWorkload.objects.count(), 0)

    def test_arrival_rate_model(self):
        self.workload_post(model_type='arrival', arrival_rps='120.5', users='')
        w = PerfWorkload.objects.get()
        self.assertEqual((w.users, str(w.arrival_rps), w.size_label), (None, '120.50', '120.50 req/s'))
        self.workload_post(name='Bad', model_type='arrival', arrival_rps='')
        self.assertEqual(PerfWorkload.objects.count(), 1)

    def test_update_bumps_version_and_names_stay_unique(self):
        self.workload_post()
        w = PerfWorkload.objects.get()
        self.workload_post(id=w.pk, users='800')
        w.refresh_from_db()
        self.assertEqual((w.users, w.version), (800, 2))
        self.workload_post(name='Other')
        r = self.workload_post(id=PerfWorkload.objects.get(name='Other').pk, name='Peak')
        self.assertContains(r, 'already exists')

    def test_delete_and_page(self):
        self.workload_post()
        page = self.client.get(reverse('perf_workloads') + f'?project={self.project.pk}')
        self.assertContains(page, 'Peak')
        self.assertContains(page, '500 users')
        self.client.post(reverse('perf_workload_delete', args=[PerfWorkload.objects.get().pk]))
        self.assertEqual(PerfWorkload.objects.count(), 0)

    def test_workloads_are_per_project(self):
        self.workload_post()
        other = Project.objects.create(name='O', key='OTH')
        page = self.client.get(reverse('perf_workloads') + f'?project={other.pk}')
        self.assertNotContains(page, 'Peak')


class ScenarioTests(Base):
    def setUp(self):
        super().setUp()
        from apitesting.models import (ApiCollection, ApiFolder, ApiTestCase, ApiWorkflow, CollectionRequest, WorkflowNode)
        from dbtesting.models import DbStep
        folder = ApiFolder.objects.create(project=self.project, environment=self.env, name='GHA')
        self.get_case = ApiTestCase.objects.create(project=self.project, environment=self.env, folder=folder, endpoint_key='GET /a', name='Get A',
                                                   method='GET', path='/a', url='http://x/a')
        self.post_case = ApiTestCase.objects.create(project=self.project, environment=self.env, folder=folder, endpoint_key='POST /b', name='Create B',
                                                    method='POST', path='/b', url='http://x/b')
        col = ApiCollection.objects.create(name='Col')
        self.req = CollectionRequest.objects.create(collection=col, project=self.project, name='Req', method='GET', url='http://x/r')
        self.flow = ApiWorkflow.objects.create(name='Flow', environment=self.env)
        WorkflowNode.objects.create(workflow=self.flow, name='n1', case=self.post_case)
        self.step = DbStep.objects.create(project=self.project, name='Count', sql='select 1 from dual')
        other = Project.objects.create(name='O', key='OTH')
        self.foreign = DbStep.objects.create(project=other, name='Foreign', sql='select 2 from dual')

    def post(self, **kw):
        data = {'project': self.project.pk, 'name': 'Peak', 'item_kind': ['case', 'workflow', 'db'],
                'item_id': [self.get_case.pk, self.flow.pk, self.step.pk], 'item_percent': ['50', '30', '20']}
        data.update(kw)
        return self.client.post(reverse('perf_scenario_save'), data, follow=True)

    def test_catalog_lists_only_this_projects_things_and_flags_writes(self):
        from . import scenarios
        cat = scenarios.catalog(self.project)
        self.assertEqual({k: len(v) for k, v in cat.items()}, {'collection': 1, 'case': 2, 'request': 1, 'workflow': 1, 'db': 1})
        risks = {c['label']: c['risk'] for c in cat['case']}
        self.assertEqual(risks['Get A'], '')
        self.assertIn('changes data', risks['Create B'])
        self.assertIn('POST', cat['workflow'][0]['risk'])
        self.assertNotIn('Foreign', [d['label'] for d in cat['db']])

    def test_create_scenario_with_api_workflow_and_database_query(self):
        self.post()
        s = PerfScenario.objects.get()
        self.assertEqual([(i['kind'], i['percent']) for i in s.items], [('case', 50.0), ('workflow', 30.0), ('db', 20.0)])
        page = self.client.get(reverse('perf_scenarios') + f'?project={self.project.pk}')
        for text in ('Get A', 'Flow', 'Count', 'Workflow', 'Database query'):
            self.assertContains(page, text)

    def test_shares_must_add_up_to_100(self):
        self.assertContains(self.post(item_percent=['50', '30', '10']), 'add up to 90')
        self.assertEqual(PerfScenario.objects.count(), 0)

    def test_items_of_another_project_or_missing_are_refused(self):
        self.post(item_id=[self.get_case.pk, self.flow.pk, self.foreign.pk])
        self.post(item_id=[self.get_case.pk, self.flow.pk, 99999])
        self.post(item_kind=['case', 'bogus', 'db'])
        self.assertEqual(PerfScenario.objects.count(), 0)

    def test_duplicate_and_empty_are_refused(self):
        self.post(item_kind=['case', 'case'], item_id=[self.get_case.pk, self.get_case.pk], item_percent=['50', '50'])
        self.post(item_kind=[''], item_id=[''], item_percent=[''])
        self.assertEqual(PerfScenario.objects.count(), 0)

    def test_update_deleted_source_and_delete(self):
        self.post()
        s = PerfScenario.objects.get()
        self.post(id=s.pk, item_percent=['40', '40', '20'])
        s.refresh_from_db()
        self.assertEqual(s.version, 2)
        self.step.delete()
        page = self.client.get(reverse('perf_scenarios') + f'?project={self.project.pk}')
        self.assertContains(page, 'No longer exists')
        self.client.post(reverse('perf_scenario_delete', args=[s.pk]))
        self.assertEqual(PerfScenario.objects.count(), 0)

    def test_workload_must_belong_to_project(self):
        other = Project.objects.create(name='O2', key='OT2')
        foreign = PerfWorkload.objects.create(project=other, name='W', users=5, mix=[])
        self.post(workload=foreign.pk)
        self.assertIsNone(PerfScenario.objects.get().workload)

    def test_dashboard_step_becomes_done(self):
        from .views import readiness
        self.assertEqual(dict((t, s) for t, s, _ in readiness(self.project))['Build performance scenarios'], 'todo')
        self.post()
        self.assertEqual(dict((t, s) for t, s, _ in readiness(self.project))['Build performance scenarios'], 'done')


class SubjectTests(ScenarioTests):
    def get(self, *picks, **kw):
        data = {'project': self.project.pk, 'pick': list(picks)}
        data.update(kw)
        return self.client.post(reverse('perf_subject_get'), data, follow=True)

    def test_scopes_are_back_to_project_api_endpoint(self):
        self.assertEqual(metrics.SCOPES, ['Project', 'API', 'Endpoint'])

    def test_get_an_api_copies_its_data(self):
        from .models import PerfSubject
        self.get(f'case:{self.post_case.pk}')
        s = PerfSubject.objects.get()
        self.assertEqual((s.kind, s.name, s.data['method'], s.data['url'], s.data['writes']), ('case', 'Create B', 'POST', 'http://x/b', True))
        self.assertEqual(s.endpoint, 'POST /b')

    def test_get_collection_workflow_and_query(self):
        from apitesting.models import ApiCollection
        from .models import PerfSubject
        col = ApiCollection.objects.get(name='Col')
        self.get(f'collection:{col.pk}', f'workflow:{self.flow.pk}', f'db:{self.step.pk}')
        got = {s.kind: s for s in PerfSubject.objects.all()}
        self.assertEqual(got['collection'].data['count'], 1)
        self.assertEqual(got['collection'].parts[0]['url'], 'http://x/r')
        self.assertEqual(got['workflow'].data['count'], 1)
        self.assertTrue(got['workflow'].data['writes'])
        self.assertIn('select 1', got['db'].data['sql'])
        self.assertEqual(got['db'].data['connection'], 'All databases')

    def test_things_of_other_projects_or_missing_are_not_fetched(self):
        from .models import PerfSubject
        self.get(f'db:{self.foreign.pk}', 'case:99999', 'bogus:1', 'case:abc')
        self.assertEqual(PerfSubject.objects.count(), 0)

    def test_getting_again_refreshes_instead_of_duplicating(self):
        from .models import PerfSubject
        self.get(f'db:{self.step.pk}')
        self.step.sql = 'select 2 from dual'
        self.step.save()
        self.get(f'db:{self.step.pk}')
        s = PerfSubject.objects.get()
        self.assertIn('select 2', s.data['sql'])

    def test_page_shows_buttons_and_fetched_data_and_remove(self):
        from .models import PerfSubject
        self.get(f'case:{self.get_case.pk}', f'db:{self.step.pk}')
        page = self.client.get(reverse('perf_targets') + f'?project={self.project.pk}')
        for text in ('data-group="api"', 'data-group="db"', 'Get A', 'http://x/a', 'select 1 from dual', 'Set target'):
            self.assertContains(page, text)
        self.client.post(reverse('perf_subject_delete', args=[PerfSubject.objects.first().pk]))
        self.assertEqual(PerfSubject.objects.count(), 1)

    def test_collection_can_be_a_scenario_item(self):
        from apitesting.models import ApiCollection
        col = ApiCollection.objects.get(name='Col')
        self.post(item_kind=['collection', 'db'], item_id=[col.pk, self.step.pk], item_percent=['70', '30'])
        self.assertEqual(PerfScenario.objects.get().items[0]['kind'], 'collection')


class LoadSettingsTests(ScenarioTests):
    def setUp(self):
        super().setUp()
        from .models import PerfSubject
        self.subject = PerfSubject.objects.create(project=self.project, kind='case', ref_id=self.get_case.pk, name='Get A', data={'method': 'GET'})

    def save(self, **kw):
        data = {'threads': '10', 'ramp_up_s': '20', 'loop_count': '5', 'max_concurrent': '5', 'simultaneous': '2'}
        data.update(kw)
        r = self.client.post(reverse('perf_subject_load', args=[self.subject.pk]), data, follow=True)
        self.subject.refresh_from_db()
        return r

    def test_save_jmeter_style_settings(self):
        self.save()
        self.assertEqual(self.subject.load, {'threads': 10, 'ramp_up_s': 20, 'loop_count': 5, 'max_concurrent': 5, 'simultaneous': 2})
        self.assertIn('10 user(s)', self.subject.load_summary)
        self.assertEqual(self.subject.load_plan, {'users_every_s': 2.0, 'total_iterations': 50})

    def test_nothing_is_assumed_when_unset(self):
        self.assertEqual(self.subject.load, {})
        self.assertEqual(self.subject.load_summary, '')
        page = self.client.get(reverse('perf_targets') + f'?project={self.project.pk}')
        self.assertContains(page, 'Load settings: not set')

    def test_rules_between_the_numbers(self):
        self.assertContains(self.save(max_concurrent='20'), 'cannot be more than the number of threads')
        self.assertContains(self.save(simultaneous='11'), 'cannot be more than the number of threads')
        self.assertContains(self.save(simultaneous='6'), 'users active at a time')
        self.assertContains(self.save(loop_count='', duration_s=''), 'loop count, or a duration')
        self.assertContains(self.save(loop_count='', duration_s='10', ramp_up_s='30'), 'ramp-up period cannot be longer')
        self.assertContains(self.save(threads=''), 'how many threads')
        self.assertEqual(self.subject.load, {})

    def test_bad_numbers(self):
        for bad in ({'threads': '0'}, {'threads': 'x'}, {'threads': '2.5'}, {'ramp_up_s': '-1'}, {'loop_count': '0'}):
            self.save(**bad)
        self.assertEqual(self.subject.load, {})

    def test_duration_instead_of_loops_and_clear(self):
        self.save(loop_count='', duration_s='60', ramp_up_s='10')
        self.assertIn('for 60 s', self.subject.load_summary)
        self.assertNotIn('total_iterations', self.subject.load_plan)
        self.save(threads='', ramp_up_s='', loop_count='', duration_s='', max_concurrent='', simultaneous='')
        self.assertEqual(self.subject.load, {})

    def test_page_has_the_settings_popup_and_shows_the_summary(self):
        self.save()
        page = self.client.get(reverse('perf_targets') + f'?project={self.project.pk}')
        for text in ('id="loadModal"', 'Number of threads (users)', 'Ramp-up period', 'Loop count', 'Max users at a time', 'Simultaneous hits',
                     '50 iterations in total'):
            self.assertContains(page, text)


class GuidedTestTests(Base):
    def test_stage_generation_per_kind(self):
        from . import quicktest as q
        load = q.generate('load', 100, 4, 60)
        self.assertEqual([x['users'] for x in load], [25, 50, 75, 100])
        stress = q.generate('stress', 100, 4, 60)
        self.assertEqual([x['users'] for x in stress], [25, 50, 75, 100, 25])                 # climbs, then back down to see recovery
        self.assertEqual([x['users'] for x in q.generate('spike', 200, 3, 30, normal_users=20)], [20, 200, 20])
        soak = q.generate('soak', 50, 4, 900)
        self.assertEqual([(x['users'], x['seconds']) for x in soak], [(50, 3600)])
        self.assertEqual(q.generate('smoke', 0, 0, 0)[0]['users'], 1)

    def test_bad_inputs(self):
        from . import quicktest as q
        for args in (('nonsense', 10, 2, 10), ('load', 0, 2, 10), ('load', 10, 0, 10), ('load', 10, 2, 0), ('load', 10**7, 2, 10), ('spike', 100, 3, 10)):
            with self.assertRaises(ValueError):
                q.generate(*args)
        with self.assertRaises(ValueError):
            q.generate('spike', 100, 3, 10, normal_users=100)                              # normal must be below the maximum

    def test_stages_endpoint(self):
        r = self.client.get(reverse('perf_quick_stages'), {'kind': 'stress', 'max_users': 40, 'steps': 4, 'seconds': 30}).json()
        self.assertEqual([x['users'] for x in r['stages']], [10, 20, 30, 40, 10])
        self.assertEqual(r['totals'], {'peak_users': 40, 'seconds': 150, 'steps': 5})
        self.assertIn('error', self.client.get(reverse('perf_quick_stages'), {'kind': 'load'}).json())

    def test_url_rules(self):
        from . import quicktest as q
        self.assertEqual(q.clean_url(' https://qa.example.gov.pk/home ')[0], 'https://qa.example.gov.pk/home')
        for bad in ('', 'qa.example.com', 'ftp://x.com', 'javascript:alert(1)', 'https://', 'https://user:pass@x.com/'):
            self.assertIsNone(q.clean_url(bad)[0], bad)

    def save(self, **kw):
        data = {'project': self.project.pk, 'name': 'Home stress', 'url': 'https://qa.example.gov.pk/home', 'method': 'GET', 'kind': 'stress',
                'stage_users': ['10', '50', '100'], 'stage_seconds': ['60', '60', '60'], 'permission': '1'}
        data.update(kw)
        return self.client.post(reverse('perf_quick_save'), data, follow=True)

    def test_save_plan_and_it_is_not_run(self):
        from .models import PerfPlan
        r = self.save()
        p = PerfPlan.objects.get()
        self.assertEqual((p.kind, p.stages, p.totals['peak_users'], p.minutes), ('stress', [{'users': 10, 'seconds': 60}, {'users': 50, 'seconds': 60}, {'users': 100, 'seconds': 60}], 100, 3.0))
        self.assertContains(r, 'Not run yet')
        self.assertContains(r, 'Step 2: 50 users')

    def test_permission_url_and_steps_are_required(self):
        from .models import PerfPlan
        self.assertContains(self.save(permission=''), 'allowed to put load')
        self.save(url='nonsense')
        self.save(name=' ')
        self.save(kind='x')
        self.save(method='TRACE')
        self.save(stage_users=['', ''], stage_seconds=['', ''])
        self.save(stage_users=['0'], stage_seconds=['60'])
        self.save(stage_users=['5.5'], stage_seconds=['60'])
        self.assertEqual(PerfPlan.objects.count(), 0)

    def test_edit_bumps_version_and_delete(self):
        from .models import PerfPlan
        self.save()
        p = PerfPlan.objects.get()
        self.save(id=p.pk, stage_users=['5'], stage_seconds=['30'])
        p.refresh_from_db()
        self.assertEqual((p.version, p.stages), (2, [{'users': 5, 'seconds': 30}]))
        self.client.post(reverse('perf_quick_delete', args=[p.pk]))
        self.assertEqual(PerfPlan.objects.count(), 0)

    def test_page_explains_each_kind_in_plain_words(self):
        page = self.client.get(reverse('perf_quick') + f'?project={self.project.pk}')
        for text in ('Smoke test', 'Load test', 'Stress test', 'Spike test', 'Soak test', 'breaking point', 'Maximum users', 'Seconds per step',
                     'allowed to put load'):
            self.assertContains(page, text)


class RunnerTests(Base):
    STAGES = [{'users': 2, 'seconds': 5}, {'users': 4, 'seconds': 5}]

    def samples(self, tmp, rows):
        """rows: (second, ms, status, expected_response) written the way k6's JSON output looks."""
        import json
        from datetime import datetime, timedelta, timezone
        t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
        lines = [json.dumps({'type': 'Metric', 'data': {}, 'metric': 'http_req_duration'})]
        for sec, ms, status, expected in rows:
            when = (t0 + timedelta(seconds=sec)).isoformat().replace('+00:00', 'Z')
            lines.append(json.dumps({'type': 'Point', 'metric': 'http_req_duration',
                                     'data': {'time': when, 'value': ms, 'tags': {'status': str(status), 'expected_response': expected}}}))
            lines.append(json.dumps({'type': 'Point', 'metric': 'vus', 'data': {'time': when, 'value': 2 if sec < 5 else 4, 'tags': {}}}))
        lines.append('{"type":"Point","metric":"http_req_dur')                    # a cut-off last line must be ignored
        path = tmp / 'samples.json'
        path.write_text('\n'.join(lines), encoding='utf-8')
        return path

    def test_parse_overall_steps_and_errors(self):
        import tempfile
        from pathlib import Path
        from . import runner
        with tempfile.TemporaryDirectory() as d:
            path = self.samples(Path(d), [(0, 100, 200, 'true'), (1, 200, 200, 'true'), (2, 300, 200, 'true'), (3, 400, 200, 'true'),
                                          (6, 1000, 500, 'false'), (7, 2000, 200, 'true'), (9, 500, 0, 'false')])
            r = runner.parse(path, self.STAGES)
        o = r['overall']
        self.assertEqual((o['samples'], o['errors'], o['min_ms'], o['max_ms']), (7, 2, 100.0, 2000.0))
        self.assertEqual(o['error_rate_pct'], round(100 * 2 / 7, 2))
        self.assertEqual([(s['samples'], s['errors']) for s in r['steps']], [(4, 0), (3, 2)])
        self.assertEqual(r['steps'][0]['avg_ms'], 250.0)
        self.assertEqual(r['statuses'], {'200': 5, '500': 1, '0': 1})
        self.assertEqual([p['users'] for p in r['timeline']], [2, 4])

    def test_nothing_measured_is_none_never_zero(self):
        import tempfile
        from pathlib import Path
        from . import runner
        with tempfile.TemporaryDirectory() as d:
            r = runner.parse(Path(d) / 'missing.json', self.STAGES)
        self.assertEqual(r['overall']['samples'], 0)
        self.assertIsNone(r['overall']['avg_ms'])
        self.assertIsNone(r['overall']['error_rate_pct'])
        self.assertEqual(r['steps'], [])

    def test_a_step_without_requests_has_no_numbers(self):
        import tempfile
        from pathlib import Path
        from . import runner
        with tempfile.TemporaryDirectory() as d:
            r = runner.parse(self.samples(Path(d), [(0, 100, 200, 'true')]), self.STAGES)
        self.assertEqual(r['steps'][1]['samples'], 0)
        self.assertIsNone(r['steps'][1]['p95_ms'])

    def test_script_carries_data_as_json_and_holds_each_step(self):
        from . import runner
        script = runner.build_script('https://x.gov.pk/a?q="1"', 'GET', self.STAGES, 2)
        self.assertIn('"url": "https://x.gov.pk/a?q=\\"1\\""', script)
        self.assertIn("executor: 'ramping-vus'", script)
        self.assertEqual(runner.step_schedule(self.STAGES), [{'duration': '1s', 'target': 2}, {'duration': '4s', 'target': 2},
                                                              {'duration': '1s', 'target': 4}, {'duration': '4s', 'target': 4}])
        self.assertEqual(runner.step_schedule([{'users': 3, 'seconds': 1}]), [{'duration': '1s', 'target': 3}])

    def test_percentile(self):
        from . import runner
        self.assertIsNone(runner.percentile([], 95))
        self.assertEqual(runner.percentile([1, 2, 3, 4, 5], 50), 3)
        self.assertEqual(runner.percentile([10], 99), 10)

    def test_k6_is_present_in_this_project(self):
        from . import runner
        path = runner.find_k6()
        if path is None:
            self.skipTest('k6 not installed here')
        self.assertIn('k6', runner.k6_version(path))


class RunScreenTests(Base):
    def setUp(self):
        super().setUp()
        from .models import PerfPlan
        self.plan = PerfPlan.objects.create(project=self.project, name='Home', url='https://qa.example.gov.pk/home', method='GET', kind='load',
                                            stages=[{'users': 5, 'seconds': 10}], permission_confirmed=True)

    def make_run(self, status='finished', **results):
        from .models import PerfRun
        res = {'overall': {'samples': 100, 'avg_ms': 400.0, 'min_ms': 50.0, 'max_ms': 3000.0, 'p90_ms': 900.0, 'p95_ms': 1800.0, 'p99_ms': 2500.0,
                           'error_rate_pct': 0.5, 'throughput_rps': 10.0, 'errors': 1},
               'steps': [{'step': 1, 'users': 5, 'seconds': 10, 'samples': 100, 'avg_ms': 400.0, 'p95_ms': 1800.0, 'p99_ms': 2500.0,
                          'error_rate_pct': 0.5, 'throughput_rps': 10.0}], 'timeline': [], 'statuses': {'200': 99, '500': 1}, 'seconds': 10}
        res.update(results)
        return PerfRun.objects.create(project=self.project, plan=self.plan, plan_name='Home', kind='load', url=self.plan.url, method='GET',
                                      stages=self.plan.stages, status=status, results=res)

    def test_start_runs_k6_in_its_own_process_and_goes_to_the_run(self):
        from unittest import mock
        from .models import PerfRun
        with mock.patch('perftesting.runner.start', return_value=(True, '')) as start:
            r = self.client.post(reverse('perf_run_start', args=[self.plan.pk]))
        run = PerfRun.objects.get()
        start.assert_called_once()
        self.assertRedirects(r, reverse('perf_run', args=[run.pk]), fetch_redirect_response=False)
        self.assertEqual((run.status, run.plan_name, run.url, run.stages), ('queued', 'Home', self.plan.url, self.plan.stages))

    def test_start_fails_clearly_when_k6_is_missing(self):
        from unittest import mock
        from .models import PerfRun
        with mock.patch('perftesting.runner.start', return_value=(False, 'k6 is not installed.')):
            r = self.client.post(reverse('perf_run_start', args=[self.plan.pk]), follow=True)
        self.assertEqual(PerfRun.objects.get().status, 'failed')
        self.assertContains(r, 'k6 is not installed.')

    def test_only_one_active_run_per_project(self):
        from unittest import mock
        from .models import PerfRun
        PerfRun.objects.create(project=self.project, plan=self.plan, plan_name='Home', kind='load', url=self.plan.url, stages=self.plan.stages,
                               status='running', k6_pid=1)
        PerfRun.objects.update(started_at=__import__('django').utils.timezone.now())
        with mock.patch('perftesting.runner.start', return_value=(True, '')) as start:
            r = self.client.post(reverse('perf_run_start', args=[self.plan.pk]), follow=True)
        start.assert_not_called()
        self.assertContains(r, 'still running')

    def test_a_run_that_never_started_does_not_hang_forever(self):
        from datetime import timedelta
        from django.utils import timezone
        from .models import PerfRun
        run = self.make_run('queued')
        PerfRun.objects.filter(pk=run.pk).update(created_at=timezone.now() - timedelta(minutes=10))
        self.client.get(reverse('perf_run', args=[run.pk]))
        run.refresh_from_db()
        self.assertEqual(run.status, 'failed')
        self.assertTrue(run.error)

    def test_stop_marks_stopped_and_kills_the_process(self):
        from unittest import mock
        run = self.make_run('running')
        run.k6_pid = 4321
        run.save()
        with mock.patch('perftesting.runner.kill') as kill, mock.patch('perftesting.runner.is_alive', return_value=True):
            self.client.post(reverse('perf_run_stop', args=[run.pk]))
        kill.assert_called_once_with(4321)
        run.refresh_from_db()
        self.assertEqual(run.status, 'stopped')

    def test_result_screen_shows_measured_numbers_and_codes(self):
        run = self.make_run()
        page = self.client.get(reverse('perf_run', args=[run.pk]))
        self.assertContains(page, 'Run #%d' % run.pk)
        self.assertContains(page, 'Step by step')
        self.assertContains(page, '"p95_ms": 1800.0')
        self.assertContains(page, 'Answers received')

    def test_status_endpoint(self):
        run = self.make_run('finished')
        d = self.client.get(reverse('perf_run_status', args=[run.pk])).json()
        self.assertEqual((d['status'], d['active'], d['results']['overall']['samples']), ('finished', False, 100))

    def test_verdicts_pass_fail_and_not_evaluated(self):
        from .views import verdicts
        self.client.post(reverse('perf_target_save'), {'project': self.project.pk, 'level': 'SLA', 'scope': 'Project', 'metric': 'p95_ms', 'value': '1500'})
        self.client.post(reverse('perf_target_save'), {'project': self.project.pk, 'level': 'SLA', 'scope': 'Project', 'metric': 'avg_ms', 'value': '500'})
        self.client.post(reverse('perf_target_save'), {'project': self.project.pk, 'level': 'SLA', 'scope': 'Project', 'metric': 'cpu_pct', 'value': '80'})
        self.client.post(reverse('perf_target_save'), {'project': self.project.pk, 'level': 'SLA', 'scope': 'Project', 'metric': 'error_rate_pct', 'value': '1'})
        PerfTarget.objects.update(status='Approved')
        got = {v['target'].metric: v['ok'] for v in verdicts(self.make_run())}
        self.assertEqual(got, {'p95_ms': False, 'avg_ms': True, 'cpu_pct': None, 'error_rate_pct': True})        # 1800 > 1500 fails; CPU was not measured

    def test_draft_targets_are_not_used_for_verdicts(self):
        from .views import verdicts
        self.client.post(reverse('perf_target_save'), {'project': self.project.pk, 'level': 'SLA', 'scope': 'Project', 'metric': 'p95_ms', 'value': '1500'})
        self.assertEqual(verdicts(self.make_run()), [])

    def test_dashboard_uses_the_latest_run_and_keeps_unmeasured_as_not_available(self):
        self.make_run()
        page = self.client.get(reverse('perf_dashboard') + f'?project={self.project.pk}')
        html = page.content.decode()
        self.assertContains(page, '400.0 ms')
        self.assertContains(page, '900.0 / 1800.0 / 2500.0 ms')
        self.assertContains(page, '0.5 %')
        self.assertNotContains(page, 'No performance test has run yet')
        self.assertIn('class="v">Not available', html)                                    # CPU, memory, database, regression
        self.assertEqual(html.count('class="v">Not available'), 6)        # + SLA and compliance: no approved target applies

    def test_a_failed_run_does_not_feed_the_dashboard(self):
        self.make_run('failed')
        page = self.client.get(reverse('perf_dashboard') + f'?project={self.project.pk}')
        self.assertContains(page, 'No performance test has run yet')

    def test_runs_list_and_plan_has_run_button(self):
        self.make_run()
        self.assertContains(self.client.get(reverse('perf_runs') + f'?project={self.project.pk}'), 'Home')
        quick = self.client.get(reverse('perf_quick') + f'?project={self.project.pk}')
        self.assertContains(quick, 'Run test')
        self.assertContains(quick, 'Last run #')
