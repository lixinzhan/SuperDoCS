#! /usr/bin/python
# -*- encoding: utf-8 -*-

import os
import re
import datetime
import logging
import urllib.parse

from django.conf import settings
from django.http import HttpResponse, HttpResponseServerError, HttpResponseRedirect
from django.template.loader import get_template
from django.shortcuts import get_object_or_404
from django.contrib.auth.decorators import login_required
from django.urls import reverse
from django.utils.translation import gettext_lazy as _

from .models import *
from .forms import *
from .views_plan import plan_search_page, get_plan_or_404

import xhtml2pdf.pisa as pisa
from io import BytesIO
import csv
import hashlib

logger = logging.getLogger(__name__)

# CSV integrity checksum algorithm. It must match what the treatment
# console importer computes over the comma-joined data-row fields
# (UTF-8). 'md5' is the legacy value; scripts/verifychecksum.py
# auto-detects either so old files keep verifying during the migration.
CHECKSUM_ALGORITHM = 'sha256'


def attachment_header(filename):
    '''Build a safe Content-Disposition value (RFC 6266): a quoted
    ASCII fallback plus the RFC 5987 UTF-8 name. Filenames are derived
    from user-entered patient data, so raw insertion into the header is
    not acceptable.'''
    ascii_name = re.sub(r'[^A-Za-z0-9._-]', '_', filename)
    utf8_name = urllib.parse.quote(filename, safe='')
    return "attachment; filename=\"%s\"; filename*=UTF-8''%s" % (
        ascii_name, utf8_name)

@login_required
def pdf_export_page(request, planid):    
    if planid=='new' or planid=='0':
        return HttpResponseRedirect(reverse(plan_search_page))

    plan = get_plan_or_404(planid)

    if os.path.isfile('user_templates/pdf_export_page.html'):
        template = get_template('user_templates/pdf_export_page.html')
    else:
        template = get_template('pdf_export_page.html')
        
    result = BytesIO()
    # context = Context({'plan':plan, 'VERSION': settings.VERSION })
    context = {'pagesize': 'Letter', 'plan':plan, 'settings': settings }
    html  = template.render(context)
    # pdf = pisa.pisaDocument(StringIO(html.encode("ISO-8859-1")), result,encod='ISO-8859-1')
    pdf = pisa.pisaDocument(BytesIO(html.encode("UTF-8")), result)

    if not pdf.err:
        fname_pdf = plan.PatientId+'_'+planid+'.pdf'
        response = HttpResponse(result.getvalue(), content_type='application/pdf')
        response['Content-Disposition'] = attachment_header(fname_pdf)
        return response

    logger.error('PDF export failed for plan %s (pisa error code %s)', planid, pdf.err)
    return HttpResponseServerError(
        _('PDF export failed. Please contact the administrator if this persists.'))

@login_required
def csv_export_page(request, planid):
    if planid=='new' or planid=='0':
        return HttpResponseRedirect(reverse(plan_search_page))
    
    plan = get_plan_or_404(planid)
    
    fname_csv = plan.PatientId+'_'+plan.Filter.Filter.Machine.MachineCode+'_'+planid+'.csv'
    
    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = attachment_header(fname_csv)
    writer = csv.writer(response)

    OutputControlCode = 0
    FractionRad = ''
    if plan.Filter.Filter.Machine.OutputControl == 'MU':
        OutputControlCode = 1
        FractionRad = '%.1f' % plan.TxTime
    elif plan.Filter.Filter.Machine.OutputControl == 'min':
        OutputControlCode = 0
        FractionRad = '%.2f' % plan.TxTime
    else:
        OutputControlCode = -1
        
    HVLCode = 0
    HVLUnit = plan.Filter.Filter.HVLUnit
    if HVLUnit == 'mm Al':
        HVLCode = 1
    elif HVLUnit == 'mm Cu':
        HVLCode = 2
    elif HVLUnit == 'mm Ti':
        HVLCode = 3
    elif HVLUnit == 'mm Pb':
        HVLCode = 4
    elif HVLUnit == 'mm H2O':
        HVLCode = 5
    
    ConeShapeCode = 0
    ConeBreadth = plan.Cone.Breadth * 10.0
    ConeWidth = plan.Cone.Width * 10.0
    if plan.Cone.Shape == 'Circle':
        ConeShapeCode = 0
        ConeWidth = ''
    elif plan.Cone.Shape == 'Square':
        ConeShapeCode = 1
        ConeWidth = ConeBreadth
    elif plan.Cone.Shape == 'Rectangle':
        ConeShapeCode = 2
    
    CutoutFile = ''
    CutoutRequired = 0
    if plan.CutoutRequired:
        CutoutRequired = 1
    CutoutShape = -1
    if plan.CutoutShape == 'Oval':
        CutoutShape = 0
    elif plan.CutoutShape == 'Rectangle':
        CutoutShape = 1
    
    patient_DOB = ''
    if plan.DOB:
        patient_DOB = datetime.datetime.strftime(plan.DOB, "%Y/%m/%d")
        
        
    # NOTE: header names and order below are consumed by the treatment-console
    # import interface; change them only in coordination with that system.
    EntryTitle = ['PlanId', 'PatientId', 'PatientDOB', 
                   'PatientLastName', 'PatientFirstName', 'PatientMiddleName',
                   'Field', 'Dosimetry', 'FractionRad', 'FractionQty', 'PlanDose',
                   'MachineSN', 'FilterCode', 'kV', 'mA', 'HVLType', 'HVLDim',
                   'ApplicatorCode', 'Shape', 'Breadth', 'Width', 'Length',
                   'CutoutRequired', 'CutoutFile',
                   'CutoutShape', 'CutoutWidth', 'CutoutLength', 'CutoutThickness',
                   'StandInOut'
                   ]
    CSVEntry = [plan.PatientId+'_'+planid,
                plan.PatientId, patient_DOB,
                plan.LastName, plan.FirstName, plan.MiddleName, 
                
                plan.PlanName,
                OutputControlCode,
                FractionRad, plan.Fractions, plan.TotalDose,
                
                plan.Filter.Filter.Machine.SerialNumber,
                plan.Filter.Filter.FilterCode,
                plan.Filter.Filter.Energy,
                plan.Filter.Filter.Current,
                HVLCode, plan.Filter.Filter.NominalHVL,
                
                plan.Cone.ConeCode, ConeShapeCode, ConeBreadth, ConeWidth,
                plan.Cone.FSD * 10.0, # convert from cm to mm for output
                
                CutoutRequired, CutoutFile, CutoutShape,
                plan.CutoutWidth * 10.0,
                plan.CutoutLength * 10.0,
                plan.CutoutThickness * 10.0,
                
                plan.StandOut * 10.0
                ]

    writer.writerow(EntryTitle)
    writer.writerow(CSVEntry)
    
    ExportCheckSum = True
    if ExportCheckSum:
        # Checksum covers the comma-joined data-row fields only (not
        # the header); see CHECKSUM_ALGORITHM above for the console
        # coordination note.
        checksum = hashlib.new(CHECKSUM_ALGORITHM)
        checksum.update(','.join(str(x) for x in CSVEntry).encode('utf-8'))
        writer.writerow([checksum.hexdigest()])

    return response
