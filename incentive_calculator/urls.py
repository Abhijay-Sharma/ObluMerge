from django.contrib import admin
from django.urls import path
from . import views

app_name = "incentive_calculator"

urlpatterns = [
    path("", views.IncentiveCalculatorWelcomeView.as_view(), name="incentive_calculator_welcome"),

    path(
        "asm/paid-only/",
        views.ASMIncentiveCalculatorPaidOnlyView.as_view(),
        name="asm_incentive_paid_only",
    ),
    path('admin-incentive-control/', views.ASMIncentivePaidUnpaidView.as_view(), name='admin_incentive_control'),
    path('admin-rsm-incentive-control/', views.RSMIncentivePaidUnpaidView.as_view(), name='admin_rsm_incentive_control'),
    path('admin-sales-head-incentive-control/', views.SalesHeadIncentivePaidUnpaidView.as_view(), name='admin_sh_incentive_control'),


    path('rsm-team-dashboard/', views.RSMTeamIncentiveDashboardView.as_view(), name='rsm_team_dashboard'),
    path('update-customer-trigger/', views.update_customer_trigger, name='update_customer_trigger'),

    path('sales-head-dashboard/', views.SalesHeadDashboardView.as_view(), name='sales_head_dashboard'),
]