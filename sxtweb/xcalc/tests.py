"""
This file demonstrates writing tests using the unittest module. These will pass
when you run "manage.py test".

Replace this with more appropriate tests for your application.
"""

import csv
import hashlib
import math
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import SESSION_KEY, get_user_model
from django.core.exceptions import ValidationError
from django.test import Client, RequestFactory, SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from resources.models import CHAMBER, CONE, DOCTOR, ELECTROMETER, FILTER, MACHINE
from xcalc.models import TREATMENTPLAN
from xcalib.models import (
    CALIBRATION,
    LOCALSTANDARD,
    MEASUREMENTSET,
    NOMINALCALIBRATION,
    OUTPUTFACTOR,
)
from .forms import TreatmentPlanForm
from .curve_fitting import getROF
from .plancalc import calcTxPlan
from .views_export import csv_export_page
from scripts.verifychecksum import csv_valid

from protocols.TG61.tests import *

class UnitTests(TestCase):
    '''General unit tests. The superuser is created once per class
    (setUpTestData); the test client is logged in per test, so view tests
    need no scaffolding of their own.'''

    @classmethod
    def setUpTestData(cls):
        user_model = get_user_model()
        cls.user = user_model.objects.create_superuser(
            'unittest', 'unittest@example.com', 'pw123456')

    def setUp(self):
        self.client.force_login(self.user)

    def test_nonnumeric_planid_returns_404(self):
        for url in ('/plan/abc/', '/plan_qa/abc/', '/planstatus/abc/',
                    '/plan/new_abc/',
                    '/plan_export/csv/abc', '/plan_export/pdf/abc'):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 404)

    def test_plansearch_get_without_search(self):
        self.assertEqual(self.client.get('/plansearch/').status_code, 200)

    def test_plansearch_paging_uses_session_search(self):
        session = self.client.session
        session['has_search'] = True
        session['maxentry'] = '10'
        session['sortkey'] = 'PatientId'
        session.save()
        for query in ('', '?page=2', '?page=9999', '?page=abc'):
            with self.subTest(query=query):
                self.assertEqual(
                    self.client.get('/plansearch/' + query).status_code, 200)

    def test_plansearch_perpage_validated_against_choices(self):
        session = self.client.session
        session['has_search'] = True
        session['maxentry'] = '20'
        session.save()
        self.client.get('/plansearch/?perpage=../evil')
        self.assertEqual(self.client.session['maxentry'], '20')
        self.client.get('/plansearch/?perpage=50')
        self.assertEqual(self.client.session['maxentry'], '50')

    def test_zero_and_new_planids_redirect_to_search(self):
        for url in ('/plan_qa/new/', '/planstatus/0/'):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 302)
                self.assertIn('/plansearch/', response['Location'])


class CsvExportTests(SimpleTestCase):
    def test_mu_is_exported_with_one_decimal_place(self):
        machine = SimpleNamespace(
            MachineCode='M1',
            OutputControl='MU',
            SerialNumber='SN1',
        )
        filter_model = SimpleNamespace(
            Machine=machine,
            FilterCode='F1',
            HVLUnit='mm Al',
            Energy=100,
            Current=10,
            NominalHVL=1.0,
        )
        plan = SimpleNamespace(
            PatientId='P1',
            Filter=SimpleNamespace(Filter=filter_model),
            TxTime=13.94,
            Cone=SimpleNamespace(
                Breadth=1.0,
                Width=1.0,
                Shape='Circle',
                FSD=100.0,
                ConeCode='C1',
            ),
            CutoutRequired=False,
            CutoutShape='',
            DOB=None,
            LastName='Test, É',
            FirstName='Patient',
            MiddleName='',
            PlanName='CSV test',
            Fractions=1,
            TotalDose=100.0,
            CutoutWidth=0.0,
            CutoutLength=0.0,
            CutoutThickness=0.0,
            StandOut=0.0,
        )
        request = RequestFactory().get('/plan_export/csv/1')
        request.user = SimpleNamespace(is_authenticated=True)

        with patch('xcalc.views_export.get_plan_or_404', return_value=plan):
            response = csv_export_page(request, '1')

        rows = list(csv.reader(StringIO(response.content.decode('utf-8'))))
        self.assertEqual(rows[1][8], '13.9')

        with TemporaryDirectory() as temp_dir:
            csv_path = Path(temp_dir) / 'export.csv'
            csv_path.write_bytes(response.content)
            self.assertTrue(csv_valid(csv_path))

            rows[1][1] = 'P2'
            with csv_path.open('w', encoding='utf-8', newline='') as csvfile:
                csv.writer(csvfile).writerows(rows)
            self.assertFalse(csv_valid(csv_path))

            with csv_path.open('w', encoding='utf-8', newline='') as csvfile:
                csv.writer(csvfile).writerows(rows[:2])
            self.assertFalse(csv_valid(csv_path))


class TreatmentTimeCalculationTests(SimpleTestCase):
    def test_missing_calibration_does_not_produce_infinite_time(self):
        filter_data = SimpleNamespace(id=1, HVL=1.0, HVLUnit='mmAl', EndEffect=0.0)
        calibration_cone = SimpleNamespace(id=1, FSD=50.0)
        plan_filter = SimpleNamespace(
            id=1,
            Cone=calibration_cone,
            Filter=filter_data,
            LastModifiedDateTime=timezone.now(),
        )
        plan = SimpleNamespace(
            Filter=plan_filter,
            Cone=SimpleNamespace(
                id=2, FSD=100.0, ConeEnd='Open',
                getEquivDiameter=lambda: 5.0,
            ),
            CutoutRequired=False,
            CutoutThickness=0.0,
            StandOut=0.0,
            SpecifyROF=False,
            TargetTissue='Air',
            TotalDose=100.0,
            Fractions=1,
            TxTime=0.0,
        )
        errors = []

        with patch('xcalc.plancalc.NOMINALCALIBRATION.objects.get',
                   return_value=SimpleNamespace(DR_Air=1.0)):
            with patch('xcalc.plancalc.CALIBRATION.objects.get',
                       side_effect=LookupError):
                with patch('xcalc.plancalc.BSF_Wat.getValue', return_value=1.0):
                    with patch('xcalc.plancalc.Mu_WatAir_air.getValue', return_value=1.0):
                        calcTxPlan(plan, errors)

        self.assertTrue(errors)
        self.assertEqual(plan.TxTime, 0.0)
        self.assertTrue(math.isfinite(plan.TxTime))


class ConeGeometryTests(SimpleTestCase):
    def cone(self, shape, breadth, width):
        return CONE(Shape=shape, Breadth=breadth, Width=width)

    def test_max_dimension_uses_the_cone_shape(self):
        self.assertEqual(self.cone('Circle', 5.0, 5.0).getMaxDimension(), 5.0)
        self.assertAlmostEqual(
            self.cone('Square', 5.0, 5.0).getMaxDimension(), math.sqrt(50.0))
        self.assertAlmostEqual(
            self.cone('Rectangle', 4.0, 3.0).getMaxDimension(), 5.0)

    def test_cone_labels_preserve_fractional_dimensions(self):
        self.assertEqual(self.cone('Circle', 7.5, 7.5).getConeShape(), 'Circ 7.5')
        self.assertEqual(self.cone('Square', 7.5, 7.5).getConeShape(), '7.5x7.5')
        self.assertEqual(self.cone('Rectangle', 7.5, 3.25).getConeShape(), '7.5x3.25')

    def test_cutout_containment_uses_circle_geometry(self):
        cone = self.cone('Circle', 10.0, 10.0)
        self.assertTrue(cone.canContainCutout('Oval', 9.0, 8.0))
        self.assertFalse(cone.canContainCutout('Oval', 10.0, 1.0))
        self.assertTrue(cone.canContainCutout('Rectangle', 6.0, 7.0))
        self.assertFalse(cone.canContainCutout('Rectangle', 8.0, 8.0))

    def test_cutout_containment_uses_aligned_square_and_rectangle_axes(self):
        square = self.cone('Square', 10.0, 10.0)
        self.assertTrue(square.canContainCutout('Rectangle', 9.0, 9.0))
        self.assertFalse(square.canContainCutout('Rectangle', 10.0, 5.0))

        rectangle = self.cone('Rectangle', 10.0, 6.0)
        self.assertTrue(rectangle.canContainCutout('Rectangle', 5.0, 9.0))
        self.assertFalse(rectangle.canContainCutout('Rectangle', 9.0, 7.0))

    def test_cutout_containment_rejects_invalid_dimensions_and_shapes(self):
        cone = self.cone('Rectangle', 10.0, 6.0)
        self.assertFalse(cone.canContainCutout('Rectangle', 0.0, 1.0))
        self.assertFalse(cone.canContainCutout('Triangle', 1.0, 1.0))
        self.assertFalse(self.cone('Rectangle', 10.0, 0.0).canContainCutout(
            'Rectangle', 1.0, 1.0))


class CommissioningChainMixin:
    '''Builds a full Active commissioning chain: machine, filter, cone,
    local standard, measurement set, absolute calibration, output factor,
    nominal calibration. Mixed into TestCase classes that need it.'''

    def setUp(self):
        self.machine = MACHINE.objects.create(
            MachineCode='T1',
            MachineName='Cutout test machine',
            MachineModel='Test',
            SerialNumber='CUTOUT-TEST',
            OutputControl='min',
        )
        filter_model = FILTER.objects.create(
            FilterCode='T1',
            FilterName='Cutout test filter',
            Machine=self.machine,
            Energy=100,
            Current=10,
            NominalHVL=1,
            HVL=1,
            LastModifiedByUser='test',
        )
        self.cone = CONE.objects.create(
            ConeCode='T1',
            ConeName='Cutout test cone',
            Machine=self.machine,
            Shape='Circle',
            Breadth=10,
            Width=10,
            FSD=100,
        )
        electrometer = ELECTROMETER.objects.create(
            ElectrometerName='Cutout test electrometer',
            ElectrometerModel='Test',
            SerialNumber='CUTOUT-TEST-E',
        )
        chamber = CHAMBER.objects.create(
            ChamberName='Cutout test chamber',
            ChamberModel='Test',
            SerialNumber='CUTOUT-TEST-C',
        )
        local_standard = LOCALSTANDARD.objects.create(
            LocalStandardId='Cutout test standard',
            Electrometer=electrometer,
            Chamber=chamber,
            HVL=1,
            Nk=1.0,
            Status='Active',
            CalibrationDate=timezone.localdate(),
            CalibratedBy='NRC',
        )
        measurement_set = MEASUREMENTSET.objects.create(
            MSetName='Cutout test measurements',
            Electrometer=electrometer,
            Chamber=chamber,
            LocalStandard=local_standard,
            Filter=filter_model,
            Cone=self.cone,
            M_LS=1,
            M_MS=1,
            Status='Active',
            CalibrationDate=timezone.localdate(),
            CalibratedByUser='test',
        )
        self.absolute_calibration = CALIBRATION.objects.create(
            CalibName='Cutout test absolute calibration',
            Filter=filter_model,
            Cone=self.cone,
            MeasurementSet=measurement_set,
            FDD=100,
            Pressure=760,
            Temperature=20,
            BeamDuration=1,
            M_std=1,
            M_opp=-1,
            M_low=1,
            MeasurementDate=timezone.localdate(),
            MeasuredByUser='test',
            LastModifiedByUser='test',
        )
        OUTPUTFACTOR.objects.create(
            ROFName='Cutout test reference output factor',
            Filter=self.absolute_calibration,
            Cone=self.cone,
            FitMethod='Default',
            ConeFactor=1,
        )
        self.calibration = NOMINALCALIBRATION.objects.create(
            NCalibName='Cutout test calibration',
            Filter=filter_model,
            Cone=self.cone,
            LastModifiedByUser='test',
        )


class TreatmentPlanCutoutValidationTests(CommissioningChainMixin, TestCase):
    def form_data(self, **overrides):
        data = {
            'Filter': str(self.calibration.pk),
            'Cone': str(self.cone.pk),
            'CutoutRequired': 'on',
            'CutoutShape': 'Oval',
            'CutoutLength': '2.0',
            'CutoutWidth': '2.0',
            'CutoutThickness': '0.2',
        }
        data.update(overrides)
        return data

    def test_invalid_cutout_dimensions_report_field_errors(self):
        for field, value in (
            ('CutoutLength', 'not-a-number'),
            ('CutoutWidth', ''),
            ('CutoutThickness', 'not-a-number'),
        ):
            with self.subTest(field=field):
                form = TreatmentPlanForm(data=self.form_data(**{field: value}))

                self.assertFalse(form.is_valid())
                self.assertIn(field, form.errors)

    def test_circle_rejects_rectangular_cutout_that_exceeds_its_diameter(self):
        form = TreatmentPlanForm(data=self.form_data(
            CutoutShape='Rectangle', CutoutLength='8.0', CutoutWidth='8.0'))

        form.is_valid()

        self.assertIn('CutoutLength', form.errors)
        self.assertIn('CutoutWidth', form.errors)

    def test_rectangle_rejects_cutout_that_exceeds_one_axis(self):
        self.cone.Shape = 'Rectangle'
        self.cone.Breadth = 10.0
        self.cone.Width = 6.0
        self.cone.save(update_fields=('Shape', 'Breadth', 'Width'))
        form = TreatmentPlanForm(data=self.form_data(
            CutoutShape='Rectangle', CutoutLength='9.0', CutoutWidth='7.0'))

        form.is_valid()

        self.assertIn('CutoutLength', form.errors)
        self.assertIn('CutoutWidth', form.errors)

    def test_square_accepts_aligned_cutout_that_fits_each_axis(self):
        self.cone.Shape = 'Square'
        self.cone.Breadth = 10.0
        self.cone.Width = 10.0
        self.cone.save(update_fields=('Shape', 'Breadth', 'Width'))
        form = TreatmentPlanForm(data=self.form_data(
            CutoutShape='Rectangle', CutoutLength='9.0', CutoutWidth='9.0'))

        form.is_valid()

        self.assertNotIn('CutoutLength', form.errors)
        self.assertNotIn('CutoutWidth', form.errors)

    def test_valid_cutout_dimensions_pass_cross_field_validation(self):
        form = TreatmentPlanForm(data=self.form_data())

        form.is_valid()

        for field in ('CutoutLength', 'CutoutWidth', 'CutoutThickness'):
            self.assertNotIn(field, form.errors)

class PasswordPolicyTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.user = user_model.objects.create_user(
            'pwuser', 'pw@example.com', 'Old-Sentinel-42')

    def password_form(self, value):
        from xcalc.forms import PasswordForm
        return PasswordForm(user=self.user, data={
            'oldpasswd': 'Old-Sentinel-42',
            'newpasswd': value,
            'checkpasswd': value,
        })

    def test_weak_passwords_rejected(self):
        for weak in ('short', 'password', '12345678', 'pwuser2024'):
            with self.subTest(password=weak):
                form = self.password_form(weak)
                self.assertFalse(form.is_valid())
                self.assertIn('newpasswd', form.errors)

    def test_strong_password_accepted(self):
        form = self.password_form('Kestrel#Flyaway9')
        self.assertTrue(form.is_valid(), form.errors)

    def test_mismatched_confirmation_rejected(self):
        from xcalc.forms import PasswordForm
        form = PasswordForm(user=self.user, data={
            'oldpasswd': 'Old-Sentinel-42',
            'newpasswd': 'Kestrel#Flyaway9',
            'checkpasswd': 'Kestrel#Flyaway8',
        })
        self.assertFalse(form.is_valid())
        self.assertIn('checkpasswd', form.errors)


class CalibrationSaveGuardTests(CommissioningChainMixin, TestCase):
    def test_save_rejects_unknown_filter_hvl_unit(self):
        self.absolute_calibration.Filter.HVLUnit = 'mm Zn'
        self.absolute_calibration.Filter.save()
        with self.assertRaises(ValidationError):
            self.absolute_calibration.save()

    def test_save_wraps_bsf_wat_out_of_range(self):
        with patch('xcalib.models.BSF_Wat.getValue',
                   side_effect=ValueError('E0102')):
            with self.assertRaises(ValidationError):
                self.absolute_calibration.save()

    def test_save_wraps_close_cone_hvl_unit(self):
        self.absolute_calibration.Cone.ConeEnd = 'PMMA3p2'
        self.absolute_calibration.Cone.save()
        with patch('xcalib.models.BSF_CloseCone.getValue',
                   side_effect=LookupError('E0131')):
            with self.assertRaises(ValidationError):
                self.absolute_calibration.save()


class ContentDispositionTests(SimpleTestCase):
    """The export filenames are built from user-entered patient data,
    so they must not be inserted raw into Content-Disposition."""

    def test_quotes_and_semicolons_are_neutralised(self):
        from xcalc.views_export import attachment_header
        evil = 'P1"; drop; x.csv'
        header = attachment_header(evil)
        self.assertTrue(header.startswith('attachment; filename="'))
        self.assertIn('filename*=UTF-8', header)
        # ASCII fallback must contain no quotes/semicolons.
        fallback = header.split('filename="')[1].split('";')[0]
        self.assertNotIn('";', fallback)
        self.assertNotIn(';', fallback)

    def test_unicode_name_percent_encoded(self):
        from xcalc.views_export import attachment_header
        header = attachment_header('计划1.csv')
        self.assertIn("filename*=UTF-8''", header)
        self.assertIn('%E8%AE%A1', header)  # percent-encoded 计
        self.assertTrue(header.endswith('.csv'))

    def test_plain_name_keeps_ascii_fallback(self):
        from xcalc.views_export import attachment_header
        self.assertEqual(
            attachment_header('MRN001_1.csv'),
            "attachment; filename=\"MRN001_1.csv\"; "
            "filename*=UTF-8''MRN001_1.csv")


class ChecksumVerificationTests(SimpleTestCase):
    def _write(self, rows):
        tmp = TemporaryDirectory()
        path = Path(tmp.name) / 'x.csv'
        with path.open('w', encoding='utf-8', newline='') as f:
            csv.writer(f).writerows(rows)
        self.addCleanup(tmp.cleanup)
        return path

    def test_sha256_digest_length_detected_and_valid(self):
        data = ['1', 'abc', '2.5']
        digest = hashlib.sha256(','.join(data).encode('utf-8')).hexdigest()
        self.assertEqual(len(digest), 64)
        path = self._write([['a', 'b', 'c'], data, [digest]])
        self.assertTrue(csv_valid(path))

    def test_legacy_md5_still_verifies(self):
        data = ['1', 'abc', '2.5']
        digest = hashlib.md5(','.join(data).encode('utf-8')).hexdigest()
        path = self._write([['a', 'b', 'c'], data, [digest]])
        self.assertTrue(csv_valid(path))

    def test_tampered_sha256_row_rejected(self):
        data = ['1', 'abc', '2.5']
        digest = hashlib.sha256(','.join(data).encode('utf-8')).hexdigest()
        path = self._write([['a', 'b', 'c'], data, [digest[:-1] + '0']])
        self.assertFalse(csv_valid(path))

    def test_bad_digest_length_rejected(self):
        data = ['1', 'abc', '2.5']
        path = self._write([['a', 'b', 'c'], data, ['deadbeef']])
        self.assertFalse(csv_valid(path))


class CutoutThicknessToleranceTests(SimpleTestCase):
    def rof_table(self, thickness=0.2):
        # Linear fit P=1, S=0 gives a cutout factor of exactly 1.0,
        # isolating the thickness-tolerance check in getROF.
        return OUTPUTFACTOR(ROFName='tolerance test', ConeFactor=1.0,
                            FitMethod='Linear', P=1.0, S=0.0,
                            CutoutThickness=thickness,
                            DequivMin=0.0, DequivMax=50.0)

    def test_thickness_matching_within_tolerance_is_accepted(self):
        # 0.2005 and 0.1995 are within abs_tol=1e-3 of 0.2
        self.assertEqual(getROF(self.rof_table(), 5.0, True, 0.2 + 9.0e-4), 1.0)
        self.assertEqual(getROF(self.rof_table(), 5.0, True, 0.2 - 9.0e-4), 1.0)

    def test_thickness_beyond_tolerance_is_rejected(self):
        with self.assertRaises(ValueError):
            getROF(self.rof_table(), 5.0, True, 0.2 + 2.0e-3)


class PlanQAPostTests(CommissioningChainMixin, TestCase):
    def setUp(self):
        super().setUp()
        from django.contrib.auth.models import Group
        user_model = get_user_model()
        self.physicist = user_model.objects.create_user(
            'phys', 'phys@example.com', 'Phys-Sentinel-7')
        group, _ = Group.objects.get_or_create(name='Physicists')
        self.physicist.groups.add(group)
        self.client.force_login(self.physicist)
        doctor = DOCTOR.objects.create(
            StaffId='DOC1', LastName='Doc', FirstName='T', MiddleName='',
            Status='Active')
        self.plan = TREATMENTPLAN.objects.create(
            PlanName='QA test', PatientId='QA1', LastName='QA',
            FirstName='T', MiddleName='', DOB=timezone.localdate(),
            TotalDose=100.0, Fractions=1, PrescriptionDepth=0,
            TargetTissue='Water', Filter=self.calibration, Cone=self.cone,
            CutoutRequired=False, CutoutShape='Oval', CutoutLength=0,
            CutoutWidth=0, CutoutThickness=0, StandOut=0, Doctor=doctor,
            SXTCalcVersion='test', ModifiedByUser='phys', TxTime=0.0)

    def post_qa(self, action):
        return self.client.post('/plan_qa/%d/' % self.plan.pk, {
            action: 'x', 'username': 'phys', 'password': 'Phys-Sentinel-7'})

    def test_approval_rejected_without_valid_calculation(self):
        response = self.post_qa('approval_submit')
        self.assertEqual(response.status_code, 200)
        self.plan.refresh_from_db()
        self.assertEqual(self.plan.ApprvStatus, 'NotApproved')

    def test_approval_granted_after_calculation(self):
        self.plan.TxTime = 2.5
        self.plan.save()
        response = self.post_qa('approval_submit')
        self.assertEqual(response.status_code, 200)
        self.plan.refresh_from_db()
        self.assertEqual(self.plan.ApprvStatus, 'Approved')
        self.assertEqual(self.plan.ApprovedBy, 'phys')

    def test_planning_submit_redirects_to_edit(self):
        response = self.post_qa('planning_submit')
        self.assertEqual(response.status_code, 302)
        self.assertIn('/plan/%d/' % self.plan.pk, response['Location'])


class LogoutPageTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.user = user_model.objects.create_superuser(
            username='logout-test-user',
            email='logout-test@example.com',
            password='test-password',
        )
        self.client = Client(enforce_csrf_checks=True)
        self.client.force_login(self.user)

    def assert_logout_form(self, response):
        self.assertContains(response, 'method="post"')
        self.assertContains(response, 'action="/logout/"')
        self.assertContains(response, 'name="csrfmiddlewaretoken"')
        self.assertContains(response, '<button type="submit"')
        self.assertIn('csrftoken', self.client.cookies)
        return self.client.cookies['csrftoken'].value

    def test_get_does_not_log_out(self):
        response = self.client.get(reverse('logout_page'))

        self.assertEqual(response.status_code, 405)
        self.assertIn(SESSION_KEY, self.client.session)

    def test_post_without_csrf_does_not_log_out(self):
        response = self.client.post(reverse('logout_page'))

        self.assertEqual(response.status_code, 403)
        self.assertIn(SESSION_KEY, self.client.session)

    def test_application_logout_form_logs_out(self):
        page = self.client.get('/help/')
        csrf_token = self.assert_logout_form(page)

        response = self.client.post(
            reverse('logout_page'),
            HTTP_X_CSRFTOKEN=csrf_token,
        )

        self.assertRedirects(response, '/')
        self.assertNotIn(SESSION_KEY, self.client.session)

    def test_admin_logout_form_logs_out(self):
        page = self.client.get(reverse('admin:index'))
        csrf_token = self.assert_logout_form(page)

        response = self.client.post(
            reverse('logout_page'),
            HTTP_X_CSRFTOKEN=csrf_token,
        )

        self.assertRedirects(response, '/')
        self.assertNotIn(SESSION_KEY, self.client.session)

