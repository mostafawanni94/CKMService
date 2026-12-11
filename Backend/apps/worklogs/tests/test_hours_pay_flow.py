"""
From approved hours to money, end to end.

Approved work is locked, priced at the rates of its work date, paid once
(never to an agency worker directly), always reaches a payslip, and after
payroll the wallet holds only what is genuinely still owed.
"""

from datetime import date, timedelta
from decimal import Decimal

from django.test import TestCase
from rest_framework.test import APIClient

from apps.core.testing import (
    attach_service_rate, make_agency, make_customer, make_employee, make_project,
    make_service, make_user, make_work_entry,
)
from apps.hr.models import PayrollPeriod, Payslip
from apps.wallet.models import AdvanceRequest, WalletTransaction
from apps.wallet.services import settle_payslip, wallet_for
from apps.worklogs.models import WorkEntry, clear_surcharge_caches

MONDAY = date(2026, 11, 9)


class FlowSetup(TestCase):
    def setUp(self):
        clear_surcharge_caches()
        self.customer = make_customer()
        self.project = make_project(customer=self.customer)
        self.service = make_service(name='Schoonmaak')
        self.rate = attach_service_rate(self.customer, self.service, Decimal('40.00'))
        self.employee = make_employee(hourly_rate=Decimal('20.00'))
        self.admin = make_user(role='admin')

    def tearDown(self):
        clear_surcharge_caches()

    def client_for(self, user):
        client = APIClient()
        client.force_authenticate(user)
        return client

    def entry(self, status='submitted', day=0, employee=None, **kwargs):
        # 09:00-17:00 with a 30 minute break: 7.5 hours.
        kwargs.setdefault('service', self.service)
        kwargs.setdefault('work_date', MONDAY + timedelta(days=day))
        return make_work_entry(
            employee=employee or self.employee, project=self.project,
            status=status, **kwargs)

    def approve(self, entry):
        response = self.client_for(self.admin).post(f'/api/worklogs/entries/{entry.id}/approve/')
        self.assertEqual(response.status_code, 200, response.data)
        entry.refresh_from_db()
        return response

    def period(self):
        return PayrollPeriod.objects.create(
            name='November', start_date=date(2026, 11, 1), end_date=date(2026, 11, 30))

    def generate(self, period):
        response = self.client_for(self.admin).post(
            f'/api/hr/payroll-periods/{period.id}/generate/')
        self.assertEqual(response.status_code, 201, response.data)
        return response.data


class ApprovedWorkIsLockedTests(FlowSetup):

    def test_an_employee_cannot_change_approved_hours(self):
        entry = self.entry()
        self.approve(entry)
        later = entry.actual_end_datetime + timedelta(hours=5)
        response = self.client_for(self.employee.user).patch(
            f'/api/worklogs/entries/{entry.id}/',
            {'actual_end_datetime': later.isoformat()}, format='json')
        self.assertEqual(response.status_code, 403)
        entry.refresh_from_db()
        self.assertEqual(entry.calculated_hours, Decimal('7.5'))

    def test_an_employee_cannot_delete_approved_hours(self):
        entry = self.entry()
        self.approve(entry)
        response = self.client_for(self.employee.user).delete(
            f'/api/worklogs/entries/{entry.id}/')
        self.assertEqual(response.status_code, 403)
        self.assertTrue(WorkEntry.objects.filter(pk=entry.pk).exists())

    def test_an_employee_cannot_change_submitted_hours(self):
        entry = self.entry(status='submitted')
        response = self.client_for(self.employee.user).patch(
            f'/api/worklogs/entries/{entry.id}/', {'notes': 'changed'}, format='json')
        self.assertEqual(response.status_code, 403)

    def test_an_employee_can_still_edit_a_draft(self):
        entry = self.entry(status='draft')
        response = self.client_for(self.employee.user).patch(
            f'/api/worklogs/entries/{entry.id}/', {'notes': 'forgot the break'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)

    def test_an_employee_cannot_approve_their_own_work(self):
        entry = self.entry(status='draft')
        response = self.client_for(self.employee.user).patch(
            f'/api/worklogs/entries/{entry.id}/', {'status': 'approved'}, format='json')
        self.assertEqual(response.status_code, 400)
        entry.refresh_from_db()
        self.assertEqual(entry.status, 'draft')

    def test_an_employee_cannot_record_work_for_someone_else(self):
        other = make_employee()
        response = self.client_for(self.employee.user).post('/api/worklogs/entries/', {
            'employee': str(other.pk), 'project': str(self.project.pk),
            'work_date': str(MONDAY),
        }, format='json')
        self.assertEqual(response.status_code, 400)

    def test_an_admin_correction_of_approved_hours_reaches_the_wallet(self):
        entry = self.entry()
        self.approve(entry)
        self.assertEqual(wallet_for(self.employee).balance, Decimal('150.00'))
        response = self.client_for(self.admin).patch(
            f'/api/worklogs/entries/{entry.id}/', {'notes': 'checked'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        entry.admin_adjusted_hours = Decimal('8.00')
        entry.save()
        self.client_for(self.admin).patch(
            f'/api/worklogs/entries/{entry.id}/', {'notes': 'corrected'}, format='json')
        self.assertEqual(wallet_for(self.employee).balance, Decimal('160.00'))

    def test_billed_work_cannot_be_rejected(self):
        from apps.invoices.billing import generate_invoice
        entry = self.entry()
        self.approve(entry)
        generate_invoice(self.customer, start=MONDAY, end=MONDAY, actor=self.admin)
        response = self.client_for(self.admin).post(
            f'/api/worklogs/entries/{entry.id}/reject/', {'reason': 'Wrong hours entered.'}, format='json')
        self.assertEqual(response.status_code, 400)
        response = self.client_for(self.admin).delete(f'/api/worklogs/entries/{entry.id}/')
        self.assertEqual(response.status_code, 403)

    def test_paid_work_cannot_be_rejected(self):
        entry = self.entry()
        self.approve(entry)
        self.generate(self.period())
        response = self.client_for(self.admin).post(
            f'/api/worklogs/entries/{entry.id}/reject/', {'reason': 'Wrong hours entered.'}, format='json')
        self.assertEqual(response.status_code, 400)


class BackOfficeAccessTests(FlowSetup):

    def test_finance_and_operations_see_work_entries(self):
        self.entry()
        for role in ('finance', 'operations'):
            response = self.client_for(make_user(role=role)).get(
                '/api/worklogs/entries/?include_past=true')
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data['count'], 1, role)

    def test_finance_cannot_edit_work_entries(self):
        entry = self.entry(status='draft')
        response = self.client_for(make_user(role='finance')).patch(
            f'/api/worklogs/entries/{entry.id}/', {'notes': 'x'}, format='json')
        self.assertEqual(response.status_code, 403)


class NotificationTests(FlowSetup):

    def test_the_employee_is_told_their_hours_were_approved(self):
        from apps.notifications.models import Notification
        entry = self.entry()
        self.approve(entry)
        self.assertTrue(Notification.objects.filter(
            recipient=self.employee.user, reference_type='worklog',
            reference_id=entry.id).exists())

    def test_admins_are_told_hours_were_submitted(self):
        from apps.notifications.models import Notification
        entry = self.entry(status='draft', work_date=date.today())
        self.client_for(self.employee.user).post(f'/api/worklogs/entries/{entry.id}/submit/')
        self.assertTrue(Notification.objects.filter(
            recipient=self.admin, notification_type=Notification.Type.WORKLOG_SUBMITTED,
        ).exists())


class FrozenRateTests(FlowSetup):

    def test_approval_freezes_both_rates(self):
        entry = self.entry()
        self.approve(entry)
        self.assertEqual(entry.customer_rate_snapshot, Decimal('40.00'))
        self.assertEqual(entry.employee_rate_snapshot, Decimal('20.00'))

    def test_a_later_rate_change_does_not_reprice_approved_work(self):
        entry = self.entry()
        self.approve(entry)
        self.rate.price = Decimal('55.00')
        self.rate.save()
        self.employee.hourly_rate = Decimal('25.00')
        self.employee.save()
        entry = WorkEntry.objects.get(pk=entry.pk)
        self.assertEqual(entry.calculated_price, Decimal('300.00'))           # 7.5 x 40
        self.assertEqual(entry.calculated_employee_payment, Decimal('150.00'))  # 7.5 x 20

    def test_old_work_approved_late_takes_the_rate_of_its_work_date(self):
        from apps.customers.models import CustomerServiceRateHistory
        from apps.employees.models import EmployeeRateHistory
        CustomerServiceRateHistory.objects.create(
            customer=self.customer, service=self.service, price=Decimal('36.00'),
            effective_from=date(2026, 1, 1), effective_to=date(2026, 11, 30))
        EmployeeRateHistory.objects.create(
            employee=self.employee, hourly_rate=Decimal('18.00'),
            effective_from=date(2026, 1, 1), effective_to=date(2026, 11, 30))
        entry = self.entry()   # worked in November, approved after the December raise
        self.approve(entry)
        self.assertEqual(entry.customer_rate_snapshot, Decimal('36.00'))
        self.assertEqual(entry.employee_rate_snapshot, Decimal('18.00'))

    def test_a_missing_rate_is_not_frozen_at_zero(self):
        unpriced = make_service(name='Glas')
        entry = self.entry(service=unpriced)
        response = self.approve(entry)
        self.assertIsNone(entry.customer_rate_snapshot)
        self.assertIn('The customer has no rate for this service, so it bills €0.',
                      response.data['warnings'])
        attach_service_rate(self.customer, unpriced, Decimal('30.00'))
        clear_surcharge_caches()
        self.assertEqual(WorkEntry.objects.get(pk=entry.pk).calculated_price, Decimal('225.00'))

    def test_a_priced_approval_has_no_warnings(self):
        response = self.approve(self.entry())
        self.assertEqual(response.data['warnings'], [])

    def test_rejecting_releases_the_rates(self):
        entry = self.entry()
        self.approve(entry)
        response = self.client_for(self.admin).post(
            f'/api/worklogs/entries/{entry.id}/reject/', {'reason': 'Please redo the hours.'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        entry.refresh_from_db()
        self.assertIsNone(entry.customer_rate_snapshot)
        self.assertIsNone(entry.employee_rate_snapshot)


class WalletFlowTests(FlowSetup):

    def test_reapproved_work_is_paid_again(self):
        entry = self.entry()
        self.approve(entry)
        self.client_for(self.admin).post(
            f'/api/worklogs/entries/{entry.id}/reject/', {'reason': 'Please redo the hours.'}, format='json')
        self.assertEqual(wallet_for(self.employee).balance, Decimal('0.00'))
        self.approve(entry)
        self.assertEqual(wallet_for(self.employee).balance, Decimal('150.00'))

    def test_agency_workers_are_paid_through_their_agency_only(self):
        agency = make_agency()
        worker = make_employee(hourly_rate=Decimal('20.00'))
        worker.current_agency = agency
        worker.save()
        entry = self.entry(employee=worker)
        self.approve(entry)
        self.assertIsNotNone(entry.agency_id)
        self.assertFalse(WalletTransaction.objects.filter(
            wallet__employee=worker, transaction_type='earning').exists())
        self.generate(self.period())
        self.assertFalse(Payslip.objects.filter(employee=worker).exists())

    def test_hours_approved_after_payroll_still_reach_the_payslip(self):
        period = self.period()
        self.approve(self.entry(day=0))
        self.generate(period)
        self.approve(self.entry(day=1))
        data = self.generate(period)
        self.assertEqual(data['payslips_extended'], 1)
        payslip = Payslip.objects.get(employee=self.employee)
        self.assertEqual(payslip.lines.count(), 2)
        self.assertEqual(payslip.gross_pay, Decimal('300.00'))

    def test_after_payroll_the_wallet_owes_nothing(self):
        # Earns 2 x 150, takes a 100 advance, and has 40 withheld.
        self.approve(self.entry(day=0))
        self.approve(self.entry(day=1))
        wallet_for(self.employee)
        advance = AdvanceRequest.objects.create(
            employee=self.employee, amount=Decimal('100.00'), reason='rent')
        advance.approve(self.admin)

        period = self.period()
        self.generate(period)
        payslip = Payslip.objects.get(employee=self.employee)
        self.assertEqual(payslip.advance_deductions, Decimal('100.00'))
        payslip.deductions += Decimal('40.00')
        payslip.save()
        payslip.recalculate()
        self.assertEqual(payslip.net_pay, Decimal('160.00'))

        response = self.client_for(self.admin).post(
            f'/api/hr/payroll-periods/{period.id}/mark_paid/')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(wallet_for(self.employee).balance, Decimal('0.00'))

    def test_an_advance_is_recovered_only_once(self):
        self.approve(self.entry(day=0))
        wallet_for(self.employee)
        AdvanceRequest.objects.create(
            employee=self.employee, amount=Decimal('50.00'), reason='x').approve(self.admin)
        self.generate(self.period())
        december = PayrollPeriod.objects.create(
            name='December', start_date=date(2026, 12, 1), end_date=date(2026, 12, 31))
        make_work_entry(employee=self.employee, project=self.project, service=self.service,
                        work_date=date(2026, 12, 7), status='submitted')
        self.approve(WorkEntry.objects.get(work_date=date(2026, 12, 7)))
        self.generate(december)
        self.assertEqual(
            Payslip.objects.get(employee=self.employee, period=december).advance_deductions,
            Decimal('0.00'))


class MarginTests(FlowSetup):

    def test_wages_are_a_cost(self):
        from apps.vat.reporting import costs
        self.approve(self.entry())
        self.generate(self.period())
        spent = costs(date(2026, 10, 1), date(2026, 12, 31))
        self.assertEqual(spent['payroll_gross'], Decimal('150.00'))
        self.assertEqual(spent['total_net'], Decimal('150.00'))
