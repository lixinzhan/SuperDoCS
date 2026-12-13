# Create your views here.
import math
import numpy as np

from django.conf import settings
from django.http import Http404, HttpResponseRedirect, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.contrib.auth.decorators import login_required
from django.urls import reverse
from django.views.decorators.csrf import csrf_protect
from django.core.paginator import Paginator, PageNotAnInteger, EmptyPage
from django.utils.translation import gettext_lazy as _
from django.utils import timezone

from common.choices import MAX_ENTRY_CHOICES
from common.errcode import ErrorCode
from xcalib.models import *
from .models import *
from .forms import *
from .plancalc import *


def get_plan_or_404(planid):
    '''Return the TREATMENTPLAN with this numeric primary key.

    The URL patterns accept any \w+ value, so a malformed id such as
    /plan/abc/ must raise Http404 instead of leaking a database
    ValueError as an unhandled server error.'''
    if not planid.isdigit():
        raise Http404('Invalid plan id: %s' % planid)
    return get_object_or_404(TREATMENTPLAN, pk=planid)


def _plansearch_num_entry(maxentry):
    if maxentry == 'All':
        return np.iinfo(np.uint32).max
    return int(maxentry)


def _plansearch_queryset_from_session(request):
    '''Rebuild the last posted plan search so that pagination links can
    re-run it as a plain GET request.

    All values were stored from a validated PlanSearchForm, so they are
    known choices and filters, not arbitrary user strings.'''
    planlist = TREATMENTPLAN.objects.filter(
        PatientId__contains=request.session.get('patientid', ''),
        LastName__contains=request.session.get('lastname', ''),
        FirstName__contains=request.session.get('firstname', ''),
        PlanName__contains=request.session.get('planname', ''),
    ).order_by(request.session.get('sortkey', '-LastModifiedDateTime'))

    planstatus = request.session.get('planstatus', '')
    if planstatus and planstatus != 'All':
        planlist = planlist.filter(PlanStatus=planstatus)
    apprvstatus = request.session.get('apprvstatus', '')
    if apprvstatus and apprvstatus != 'All':
        planlist = planlist.filter(ApprvStatus=apprvstatus)
    return planlist


def _plansearch_paginate(request, planlist):
    num_entry = _plansearch_num_entry(request.session.get('maxentry', '20'))
    paginator = Paginator(planlist, num_entry)
    try:
        page = int(request.GET.get('page', '1'))
    except ValueError:
        page = 1
    try:
        return paginator.page(page)
    except (PageNotAnInteger, EmptyPage):
        return paginator.page(paginator.num_pages)


@csrf_protect        
@login_required
def plan_search_page(request):
    form = PlanSearchForm(request.POST or None)
    planpage = []
    if request.method == 'POST':
        if 'new_plan_submit' in request.POST and form.is_valid():
            return HttpResponseRedirect(reverse(plan_edit_page, args=('new',)))
        elif 'search_plan_submit' in request.POST and form.is_valid():
            input = form.cleaned_data
            for key in ('patientid', 'lastname', 'firstname', 'planname',
                        'planstatus', 'apprvstatus', 'maxentry'):
                request.session[key] = input[key]
            request.session['sortkey'] = input['orderby']
            request.session['has_search'] = True

            planlist = TREATMENTPLAN.objects.filter(
                PatientId__contains=input['patientid'],
                LastName__contains=input['lastname'],
                FirstName__contains=input['firstname'],
                PlanName__contains=input['planname'],
            ).order_by(input['orderby'])

            if input['planstatus'] != '' and input['planstatus'] != 'All':
                planlist = planlist.filter(PlanStatus=input['planstatus'])
            if input['apprvstatus'] != '' and input['apprvstatus'] != 'All':
                planlist = planlist.filter(ApprvStatus=input['apprvstatus'])

            planpage = _plansearch_paginate(request, planlist)
    else:
        if request.session.get('has_search'):
            perpage = request.GET.get('perpage')
            if perpage is not None and perpage in dict(MAX_ENTRY_CHOICES):
                request.session['maxentry'] = perpage
            planpage = _plansearch_paginate(
                request, _plansearch_queryset_from_session(request))

    variables = {
            'site_tab': 'search',
            'form':form,
            'planpage': planpage,
            'max_entry_choices': MAX_ENTRY_CHOICES,
            'current_maxentry': request.session.get('maxentry', ''),
        }

    return render(request, 'plan_search_page.html', variables)

@csrf_protect
@login_required
def plan_status_page(request, planid):    
    access = 'read'
    
    if planid=='new' or planid=='0':
        return HttpResponseRedirect(reverse(plan_search_page))

    plan = get_plan_or_404(planid)
    
    if request.method=='POST':
        statusform = PlanStatusForm(user=request.user,data=request.POST)
    else:
        statusform = PlanStatusForm(user=request.user,
                                    initial={'planstatus':plan.PlanStatus,'username':request.user})

    if request.method=='POST':
        if 'cancel_submit' in request.POST:
            return HttpResponseRedirect(reverse(plan_edit_page,args=(planid,)))                
        elif 'change_submit' in request.POST:
            if statusform.is_valid():
                status = statusform.cleaned_data
                TREATMENTPLAN.objects.filter(pk=plan.pk).update(PlanStatus=status['planstatus'])
                TREATMENTPLAN.objects.filter(pk=plan.pk).update(StatusChangedBy=status['username'])
                TREATMENTPLAN.objects.filter(pk=plan.pk).update(StatusChangeDateTime=timezone.now())
                plan.PlanStatus=status['planstatus'] # This is set for correct webpage display.
                return HttpResponseRedirect(reverse(plan_edit_page,args=(planid,)))
        
    variables = {
        'site_tab': 'planning',
        'page_id': 'status',
        'planid': planid,
        'statusform': statusform,
        'access': access,
    }
        
    return render(request, 'plan_status_page.html', variables)

@csrf_protect
@login_required
def plan_qa_page(request, planid):

    access = 'read'
    
    if planid=='new' or planid=='0':
        return HttpResponseRedirect(reverse(plan_search_page))

    plan = get_plan_or_404(planid)
    authform = AuthForm(user=request.user,data=request.POST or None)
    if request.method=='POST':
        if 'planning_submit' in request.POST:
            return HttpResponseRedirect(reverse(plan_edit_page,args=(planid,)))                
        elif 'approval_submit' in request.POST:
            if authform.is_valid():
                auth = authform.cleaned_data
                if not math.isfinite(plan.TxTime) or plan.TxTime <= 0:
                    authform.add_error(None, _('Plan calc issue or no calc yet.'))
                else:
                    TREATMENTPLAN.objects.filter(pk=plan.pk).update(ApprvStatus='Approved')
                    TREATMENTPLAN.objects.filter(pk=plan.pk).update(ApprovedBy=auth['username'])
                    TREATMENTPLAN.objects.filter(pk=plan.pk).update(ApprvDateTime=timezone.now())
                    plan.ApprvStatus='Approved' # This is set for correct webpage display.
        elif 'unapprv_submit' in request.POST:
            if authform.is_valid():
                auth=authform.cleaned_data
                TREATMENTPLAN.objects.filter(pk=plan.pk).update(ApprvStatus='UnApproved')
                TREATMENTPLAN.objects.filter(pk=plan.pk).update(ApprovedBy=auth['username'])
                TREATMENTPLAN.objects.filter(pk=plan.pk).update(ApprvDateTime=timezone.now())
                plan.ApprvStatus='UnApproved' # This is set for correct webpage display.

    # Unbound form only: the QA page displays the stored plan; POST
    # branches act on authform. (M11: bound form was built and discarded
    # on every POST, running needless active-calibration queries.)
    planform = TreatmentPlanForm(instance=plan)

    variables = {
        'site_tab': 'plan_qa',
        'planid': planid,
        'plan': plan,
        'planform': planform,
        'authform': authform,
        'access': access,
    }
        
    return render(request, 'plan_qa_page.html', variables)

@login_required
def plan_cone_options(request):
    planform = TreatmentPlanForm(data={'Filter': request.GET.get('filter', '')})
    cones = planform.fields['Cone'].queryset.order_by('ConeName')
    return JsonResponse({
        'cones': [{'id': cone.pk, 'label': str(cone)} for cone in cones]
    })


@csrf_protect    
@login_required
def plan_edit_page(request, planid):
    if not license_is_valid():
        return HttpResponseRedirect(license_page)

    access = 'edit'
    changeflag = 'none'
    errlist = []
    autoROF = 0.0
    
    if planid[:3]=='new':
        plan = TREATMENTPLAN()
    else:
        plan = get_plan_or_404(planid)

    #if 'plan_action_submit' in request.POST:
    #    actionform = PlanActionForm(request.POST)
    #    if actionform.is_valid():
    #        action = actionform.cleaned_data['PlanAction']
    #        if action=='CopyPlan' and planid[:3]=='new':
    #            return HttpResponseRedirect(reverse(plan_edit_page, args=('new',)))
    #        elif action=='CopyPlan':
    #            return HttpResponseRedirect(reverse(plan_edit_page, args=('new_'+planid,)))
    #else:
    #    actionform = PlanActionForm()
        
    if any(cmd_submit in request.POST \
           for cmd_submit in ('cancel_submit','qa_submit','save_submit','calc_submit','copy_submit')):
        if planid[:4]=='new_' and planid[4:]:
            oldplanid = planid[4:]
            oldplan = get_plan_or_404(oldplanid)                
            copyPlanSetup(plan,oldplan)
            planform = TreatmentPlanForm(instance=plan,data=request.POST)
            planid = 'new'                
        elif planid=='new':
            planform = TreatmentPlanForm(request.POST)
        else:
            # autoROF = plan.ROF_Exposure ########### autoROF ###########
            planform = TreatmentPlanForm(instance=plan,data=request.POST)
           
        if 'cancel_submit' in request.POST:
            return HttpResponseRedirect(reverse(plan_search_page, args=(None)))
        elif planform.is_valid():
            getPlanFormData(plan, planform)
            plan.ModifiedByUser = request.user.username
            if not plan.SXTCalcVersion:
                plan.SXTCalcVersion = settings.VERSION
            if plan.DoseCalibDate is None:
                plan.DoseCalibDate = timezone.localdate(plan.Filter.LastModifiedDateTime)
            
            if 'save_submit' in request.POST:
                saved_plan=planform.save()
                if planid=='new':
                    return HttpResponseRedirect(reverse(plan_edit_page,args=(saved_plan.pk,)))
            elif 'qa_submit' in request.POST:
                if planid=='new':
                    saved_plan=planform.save()                
                    return HttpResponseRedirect(reverse(plan_qa_page,args=(saved_plan.pk,)))
                else:
                    return HttpResponseRedirect(reverse(plan_qa_page,args=(planid,)))                
            #elif 'copy_submit' in request.POST:
            #    return HttpResponseRedirect(reverse(plan_edit_page, args=('new_'+str(plan.pk),)))
            elif 'calc_submit' in request.POST:
                calcTxPlan(plan, errlist)
                if not plan.SpecifyROF:
                    autoROF=plan.ROF_Exposure  ####### autoROF #######
                changeflag = 'newcalc'
                if planid=='new':
                    plan.PlanStatus = 'Active'
                    plan.StatusChangedBy = 'nobody'
                    plan.StatusChangeDateTime = timezone.now()
                    plan.ApprvStatus = 'NotApproved'
                    plan.ApprovedBy = 'nobody'
                    plan.ApprvDateTime = timezone.now()
                planform = TreatmentPlanForm(instance=plan)
    else: # not request.POST
        if planid[:4]=='new_' and planid[4:]:
            oldplanid = planid[4:]
            oldplan = get_plan_or_404(oldplanid)                
            copyPlanSetup(plan,oldplan)
            planform = TreatmentPlanForm(instance=plan)
            planid = 'new'                
        elif planid=='new':
            planform = TreatmentPlanForm()
        else:
            # autoROF = plan.ROF_Exposure ########### autoROF ###########
            planform = TreatmentPlanForm(instance=plan)
            
    error = ''
    if errlist:
        if errlist[0][:3] == 'ERR':
            error = errlist[0]
        else:
            error = ErrorCode.get(errlist[0], _('%s: unmapped error code.') % errlist[0])
        
    variables = {
        'site_tab': 'planning',
        'planid': planid,
        'plan': plan,
        'planform': planform,
        #'actionform': actionform,
        'changeflag': changeflag,
        'access': access,
        'error': error,
        'autoROF': autoROF
    }
    return render(request, 'plan_edit_page.html', variables)
