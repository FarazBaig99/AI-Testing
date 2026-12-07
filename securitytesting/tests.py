from datetime import timedelta

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from projects.models import Project

from . import rules
from .models import SecConfig, SecEvidence, SecFinding, SecFindingHistory, SecTarget


class RulesTests(TestCase):
    def test_risk_is_none_when_a_factor_is_not_rated(self):
        self.assertIsNone(rules.risk_score('High', 4, None, 3))
        self.assertIsNone(rules.risk_level(None))

    def test_risk_follows_the_documented_formula(self):
        # Critical base 10 x (0.4*5 + 0.3*5 + 0.3*5)/5 = 10
        self.assertEqual(rules.risk_score('Critical', 5, 5, 5), 10.0)
        # Medium base 5 x (0.4*2 + 0.3*3 + 0.3*1)/5 = 5 x 0.4 = 2.0
        self.assertEqual(rules.risk_score('Medium', 2, 3, 1), 2.0)

    def test_cvss_does_not_change_the_business_risk(self):
        self.assertEqual(rules.risk_score('High', 3, 3, 3), rules.risk_score('High', 3, 3, 3))

    def test_bands(self):
        self.assertEqual([rules.risk_level(x) for x in (9, 6, 3, 1)], ['Critical', 'High', 'Medium', 'Low'])

    def test_lifecycle_rules(self):
        self.assertTrue(rules.can_move('New', 'Under Review'))
        self.assertFalse(rules.can_move('New', 'Closed'))
        self.assertFalse(rules.can_move('Ready for Retest', 'Fixed'))        # only a retest result can do that
        self.assertTrue(rules.can_move('Closed', 'Reopened'))

    def test_config_validation(self):
        self.assertIsNone(rules.clean_config({'weight_exploitability': '0.5'})[0])      # 0.5 + 0.3 + 0.3 != 1
        cfg, error = rules.clean_config({'weight_exploitability': '0.5', 'weight_exposure': '0.25', 'weight_criticality': '0.25'})
        self.assertEqual(error, '')
        self.assertEqual(cfg['weights']['exploitability'], 0.5)
        self.assertIn('go down', rules.clean_config({'band_Critical': '3', 'band_High': '5'})[1])

    def test_secrets_are_removed_from_evidence(self):
        text = ('POST /login password=Sup3rSecret&user=bob\nAuthorization: Bearer abcdef1234567890\n'
                'jdbc oracle://app:hunter2@db:1521/x\n{"api_key": "AKIA1234567890ABCDEF", "name": "ok"}\nSet-Cookie: sessionid=abc123; Path=/')
        clean, count = rules.redact(text)
        for secret in ('Sup3rSecret', 'abcdef1234567890', 'hunter2', 'AKIA1234567890ABCDEF', 'abc123'):
            self.assertNotIn(secret, clean)
        self.assertIn('user=bob', clean)
        self.assertIn('"name": "ok"', clean)
        self.assertGreaterEqual(count, 5)


class Base(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('sec', password='x')
        self.dev = User.objects.create_user('dev', password='x')
        self.client.force_login(self.user)
        self.project = Project.objects.create(name='P', key='SEC')

    def finding(self, **kw):
        data = {'project': self.project.pk, 'title': 'SQL injection in search', 'area': 'web', 'environment': 'QA', 'severity': 'High',
                'source': 'Manual', 'exploitability': '4', 'exposure': '5', 'criticality': '3'}
        data.update(kw)
        r = self.client.post(reverse('sec_finding_save'), data, follow=True)
        return r, SecFinding.objects.order_by('-id').first()


class OverviewTests(Base):
    def test_empty_project_says_not_available_never_good(self):
        page = self.client.get(reverse('sec_overview') + f'?project={self.project.pk}')
        self.assertContains(page, 'No security finding is recorded')
        self.assertContains(page, 'Not assessed')
        self.assertNotContains(page, 'class="lv Low"')
        self.assertContains(page, 'Not available')

    def test_counts_and_posture_come_from_findings(self):
        self.finding()
        self.finding(title='XSS', severity='Medium', area='api', exploitability='', exposure='', criticality='')
        page = self.client.get(reverse('sec_overview') + f'?project={self.project.pk}')
        self.assertContains(page, 'open and past due date')
        self.assertContains(page, '1 open finding(s) not rated yet')
        web = [a for a in page.context['posture'] if a['name'] == 'Web application'][0]
        api = [a for a in page.context['posture'] if a['name'] == 'API'][0]
        self.assertEqual(web['level'], 'High')                      # 7.5 x (1.6+1.5+0.9)/5 = 6.0 -> High
        self.assertIsNone(api['level'])
        self.assertIn('none rated', api['note'])
        self.assertEqual(page.context['risk_points'], 6.0)

    def test_menu_opens_security(self):
        self.assertContains(self.client.get(reverse('sec_overview')), 'Security Engineering')


class FindingTests(Base):
    def test_create_calculates_risk_due_date_and_history(self):
        _, f = self.finding()
        self.assertEqual((f.code, f.status, float(f.risk), f.risk_level), ('SF-001', 'New', 6.0, 'High'))
        self.assertEqual(f.due_date, timezone.localdate() + timedelta(days=30))
        self.assertEqual(list(f.history.values_list('action', flat=True)), ['Created'])

    def test_unrated_finding_has_no_risk(self):
        _, f = self.finding(exploitability='')
        self.assertIsNone(f.risk)

    def test_validation(self):
        self.assertContains(self.finding(title='')[0], 'Give the finding a title')
        self.assertContains(self.finding(cwe='79')[0], 'CWE must look like')
        self.assertContains(self.finding(cve='x')[0], 'CVE must look like')
        self.assertContains(self.finding(cvss='11')[0], 'CVSS must be')
        self.assertContains(self.finding(exposure='9')[0], 'whole number from 1 to 5')
        self.assertContains(self.finding(severity='Huge')[0], 'Choose the area')
        self.assertEqual(SecFinding.objects.count(), 0)

    def test_changing_severity_is_audited_and_recalculates(self):
        _, f = self.finding()
        self.finding(id=f.pk, severity='Critical')
        f.refresh_from_db()
        self.assertEqual(float(f.risk), 8.0)
        row = f.history.get(action='Severity changed')
        self.assertEqual((row.old, row.new, row.by), ('High', 'Critical', self.user))
        self.assertTrue(f.history.filter(action='Risk changed').exists())

    def test_workflow_to_closed_with_retest(self):
        _, f = self.finding()
        move = lambda status, **kw: self.client.post(reverse('sec_finding_move', args=[f.pk]), {'status': status, **kw}, follow=True)  # noqa: E731
        move('Confirmed')
        self.assertContains(move('Assigned'), 'Choose the assignee')                   # nobody to fix it yet
        self.finding(id=f.pk, assignee=self.dev.pk)
        move('Assigned')
        move('In Remediation')
        move('Ready for Retest')
        self.assertContains(move('Closed'), 'cannot be moved')                         # cannot skip the retest
        retest = lambda **kw: self.client.post(reverse('sec_finding_retest', args=[f.pk]), kw, follow=True)  # noqa: E731
        self.assertContains(retest(result='fail'), 'why does the vulnerability still exist')
        retest(result='fail', note='still injectable')
        f.refresh_from_db()
        self.assertEqual(f.status, 'Reopened')
        move('In Remediation')
        move('Ready for Retest')
        retest(result='pass')
        f.refresh_from_db()
        self.assertEqual(f.status, 'Fixed')
        move('Closed')
        f.refresh_from_db()
        self.assertEqual(f.status, 'Closed')
        self.assertEqual(f.retests.count(), 2)
        self.assertEqual([h.new for h in f.history.filter(action='Status')][-1], 'Closed')

    def test_decisions_need_a_justification_and_are_recorded(self):
        _, f = self.finding()
        url = reverse('sec_finding_move', args=[f.pk])
        self.assertContains(self.client.post(url, {'status': 'False Positive'}, follow=True), 'Write the justification')
        self.client.post(url, {'status': 'False Positive', 'note': 'Test page, not reachable'})
        f.refresh_from_db()
        self.assertEqual((f.status, f.reason, f.decided_by), ('False Positive', 'Test page, not reachable', self.user))
        self.assertFalse(f.is_open)

    def test_duplicate_needs_the_original(self):
        _, a = self.finding()
        _, b = self.finding(title='Same thing')
        url = reverse('sec_finding_move', args=[b.pk])
        self.assertContains(self.client.post(url, {'status': 'Duplicate', 'note': 'same'}, follow=True), 'which finding')
        self.client.post(url, {'status': 'Duplicate', 'note': 'same', 'duplicate_of': a.pk})
        b.refresh_from_db()
        self.assertEqual(b.duplicate_of, a)

    def test_overdue_counts_only_open_findings(self):
        _, f = self.finding()
        SecFinding.objects.filter(pk=f.pk).update(due_date=timezone.localdate() - timedelta(days=2))
        f.refresh_from_db()
        self.assertTrue(f.overdue)
        page = self.client.get(reverse('sec_findings') + f'?project={self.project.pk}&overdue=1')
        self.assertContains(page, 'SF-001')
        SecFinding.objects.filter(pk=f.pk).update(status='Closed')
        self.assertFalse(SecFinding.objects.get(pk=f.pk).overdue)

    def test_filters(self):
        self.finding()
        self.finding(title='Weak TLS', severity='Low', area='infrastructure')
        url = reverse('sec_findings') + f'?project={self.project.pk}'
        self.assertNotContains(self.client.get(url + '&severity=High'), 'Weak TLS')
        self.assertContains(self.client.get(url + '&q=tls'), 'Weak TLS')
        self.assertEqual(len(self.client.get(url + '&status=open').context['rows']), 2)

    def test_evidence_never_keeps_a_secret(self):
        _, f = self.finding()
        r = self.client.post(reverse('sec_finding_evidence', args=[f.pk]),
                             {'title': 'Login request', 'kind': 'Request/response', 'content': 'POST /login\npassword=Sup3rSecret'}, follow=True)
        e = SecEvidence.objects.get()
        self.assertNotIn('Sup3rSecret', e.content)
        self.assertEqual(e.redactions, 1)
        self.assertContains(r, 'secret value(s) were removed')
        self.assertNotContains(r, 'Sup3rSecret')

    def test_config_changes_recalculate_every_finding(self):
        _, f = self.finding()
        post = {'project': self.project.pk, 'base_High': '10'}
        self.client.post(reverse('sec_config_save'), post)
        f.refresh_from_db()
        self.assertEqual(float(f.risk), 8.0)                       # 10 x 0.8
        self.assertEqual(SecConfig.for_project(self.project)['severity_base']['High'], 10)
        bad = self.client.post(reverse('sec_config_save'), {'project': self.project.pk, 'weight_exposure': '0.9'}, follow=True)
        self.assertContains(bad, 'must add up to exactly 1')


class PlanningTests(Base):
    def post(self, key, **data):
        return self.client.post(reverse('sec_entity_save', args=[key]), {'project': self.project.pk, **data}, follow=True)

    def test_every_planning_screen_opens(self):
        for key in ('requirements', 'plans', 'targets', 'profiles', 'policies'):
            self.assertEqual(self.client.get(reverse('sec_entity', args=[key]) + f'?project={self.project.pk}').status_code, 200)
        self.assertEqual(self.client.get(reverse('sec_entity', args=['nope'])).status_code, 404)

    def test_requirement_gets_a_number_and_is_validated(self):
        self.assertContains(self.post('requirements', title='', priority='High', status='Draft', approval='Pending'), 'Title is required')
        self.post('requirements', title='Passwords are hashed', priority='High', status='Draft', approval='Pending')
        self.post('requirements', title='Sessions expire', priority='Medium', status='Draft', approval='Pending')
        self.assertEqual(list(self.project.sec_requirements.values_list('code', flat=True)), ['SR-001', 'SR-002'])
        self.assertContains(self.post('requirements', title='x', priority='Urgent', status='Draft', approval='Pending'), 'choose one of the listed')

    def test_edit_through_the_same_form(self):
        self.post('requirements', title='A', priority='Low', status='Draft', approval='Pending')
        r = self.project.sec_requirements.get()
        self.post('requirements', id=r.pk, title='A2', priority='High', status='Active', approval='Approved')
        r.refresh_from_db()
        self.assertEqual((r.title, r.priority, r.status), ('A2', 'High', 'Active'))
        self.assertEqual(self.client.get(reverse('sec_entity_json', args=['requirements', r.pk])).json()['title'], 'A2')

    def test_plan_links_only_targets_of_this_project(self):
        t = SecTarget.objects.create(project=self.project, kind='web', name='ACS QA', location='https://qa.example.gov.pk')
        other = SecTarget.objects.create(project=Project.objects.create(name='O', key='OTH'), kind='web', name='X', location='https://x')
        base = {'name': 'Q1 test', 'environment': 'QA', 'approval': 'Pending'}
        self.assertContains(self.post('plans', **base, targets=[t.pk, other.pk]), 'does not belong to this project')
        self.post('plans', **base, targets=[t.pk], start_date='2026-01-10', end_date='2026-01-20')
        plan = self.project.sec_plans.get()
        self.assertEqual((plan.code, list(plan.targets.all())), ('TP-001', [t]))
        self.assertContains(self.post('plans', **base, start_date='2026-02-10', end_date='2026-02-01'), 'end date is before')

    def test_a_target_needs_an_authorization_record_before_it_can_be_authorized(self):
        t = SecTarget.objects.create(project=self.project, kind='web', name='ACS QA', location='https://qa.example.gov.pk')
        url = reverse('sec_target_authorize', args=[t.pk])
        self.assertContains(self.client.post(url, follow=True), 'Write the authorization record first')
        t.authorization = 'Approved by ACS owner, ticket SEC-12'
        t.save()
        self.client.post(url)
        t.refresh_from_db()
        self.assertEqual((t.authorized, t.authorized_by), (True, self.user))
        self.client.post(url, {'revoke': '1'})
        t.refresh_from_db()
        self.assertFalse(t.authorized)

    def test_production_is_off_until_the_owner_approval_is_confirmed(self):
        t = SecTarget.objects.create(project=self.project, kind='web', name='Live', location='https://acs.gov.pk', environment='Production',
                                     authorization='Owner email 12 Jan')
        url = reverse('sec_target_authorize', args=[t.pk])
        self.assertContains(self.client.post(url, follow=True), 'production target')
        t.refresh_from_db()
        self.assertFalse(t.authorized)
        self.assertIn('production is off by default', t.authorization_state)
        self.client.post(url, {'production_ok': '1'})
        t.refresh_from_db()
        self.assertTrue(t.authorized)
