from django.shortcuts import render

# Create your views here.
from datetime import date, timedelta, datetime
from decimal import Decimal
from collections import defaultdict

from django.views.generic import TemplateView
from django.db.models import Prefetch
from calendar import monthrange

from customer_dashboard.models import SalesPerson, Customer, CustomerVoucherStatus
from tally_voucher.models import Voucher, VoucherStockItem
from incentive_calculator.models import ProductIncentive, ProductIncentiveTier, CustomerIncentiveTrigger
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied
from access_control.mixins import RBACViewMixin
from access_control.services import can, get_user_effective_permissions, scope_queryset
from django.shortcuts import redirect, get_object_or_404
from django.contrib import messages
from django.utils import timezone
from django.db.models import Sum
from decimal import Decimal
from incentive_calculator.models import ProductIncentive, ProductIncentiveTier, IncentivePaymentStatus
from merger.settings import LOGIN_REDIRECT_URL
from django.http import JsonResponse
from django.views.decorators.http import require_POST
from decimal import Decimal, ROUND_HALF_UP
from incentive_calculator.models import ProductIncentive, ProductIncentiveTier, IncentivePaymentStatus, CustomerIncentiveTrigger
from proforma_invoice.models import ProductPrice
from django.db.models import Q


# Create your views here.

def get_effective_product_tax_and_msp(item_name, voucher_date, base_tax_rate, base_msp):
    """
    Centralized resolver for effective tax rate and MSP based on transaction date.

    Business Rules:
    - Molekur 0.76 (e.g., 'Molekur pro s 0.76mm'):
        * Prior to Oct 01, 2026: 18% GST, MSP = 120.00
        * From Oct 01, 2026 onwards: 5% GST, MSP = 119.00
    - Other products:
        * Tax rate defaults to base_tax_rate from ProductPrice, falling back to 18% if missing or 0.
        * MSP remains base_msp from ProductIncentive.
    """
    resolved_tax = base_tax_rate if (base_tax_rate and base_tax_rate > 0) else Decimal("18.00")
    if not item_name:
        return resolved_tax, base_msp

    name_clean = item_name.strip().lower()

    if "molekur" in name_clean and "0.76" in name_clean:
        v_date = voucher_date
        if isinstance(v_date, datetime):
            v_date = v_date.date()

        if v_date and v_date >= date(2026, 10, 1):
            return Decimal("5.00"), Decimal("119.00")
        else:
            return Decimal("18.00"), Decimal("120.00")

    return resolved_tax, base_msp


def get_effective_product_tax_and_msp(item_name, voucher_date, base_tax_rate, base_msp):
    """
    Centralized resolver for effective tax rate and MSP based on transaction date.

    Business Rules:
    - All Molekur sheets (including Pro S, One S, Pro Neo, Nova, Template, etc.):
        * Prior to Oct 28, 2026: 18% GST
        * From Oct 28, 2026 onwards: 5% GST
        * MSP always remains base_msp from ProductIncentive.
    - Non-Molekur products:
        * Tax rate defaults to base_tax_rate from ProductPrice, falling back to 18% if missing or 0.
        * MSP remains base_msp from ProductIncentive.
    """
    resolved_tax = base_tax_rate if (base_tax_rate and base_tax_rate > 0) else Decimal("18.00")
    if not item_name:
        return resolved_tax, base_msp

    name_clean = item_name.strip().lower()

    # All Molekur aligner / thermoforming sheets
    if "molekur" in name_clean:
        v_date = voucher_date
        if isinstance(v_date, datetime):
            v_date = v_date.date()

        # Date boundary for GST revision: October 28, 2026
        is_post_oct28 = bool(v_date and v_date >= date(2026, 10, 28))
        tax_rate = Decimal("5.00") if is_post_oct28 else Decimal("18.00")

        return tax_rate, base_msp

    return resolved_tax, base_msp


def gst_deduction(gross_amount, tax_rate):
    """
    Extracts GST from a tax-inclusive gross incentive amount:
        net = gross / (1 + tax_rate / 100)
        tax_deducted = gross - net
    (18% GST -> 15.25% effective deduction, 5% GST -> 4.76% effective deduction).
    """
    gross = Decimal(str(gross_amount or 0))
    rate = Decimal(str(tax_rate or 0))
    if gross <= 0 or rate <= 0:
        return Decimal("0.00"), gross.quantize(Decimal("0.01"))
    net = (gross / (Decimal("1") + (rate / Decimal("100")))).quantize(Decimal("0.01"))
    tax_deducted = (gross - net).quantize(Decimal("0.01"))
    return tax_deducted, net


EXCLUDED_SALESPERSON_NAMES = [
    'abhijay', 'aryan', 'charan', 'danish', 'jackson', 'mukesh',
    'nimit', 'online', 'raman', 'vibhuti', 'online order', 'test1'
]


def get_salesperson_exclusion_q():
    """Builds a case-insensitive Q object to filter out non-sales and inactive accounts."""
    q_filter = Q()
    for name in EXCLUDED_SALESPERSON_NAMES:
        q_filter |= Q(name__iexact=name)
    return q_filter


def get_sales_head_profile():
    """Returns the SalesPerson profile for the Sales Head dynamically via RBAC with fallback."""
    sp = SalesPerson.objects.filter(
        user__employee_profile__role_assignments__role__role_key='sales_head',
        user__employee_profile__role_assignments__is_active=True
    ).first()
    if not sp:
        sp = SalesPerson.objects.filter(name__iexact='Bhavya').first()
    return sp


def get_rsm_salespersons_qs():
    """Returns the queryset of Regional Sales Managers (RSMs) dynamically via RBAC (excluding Sales Head)."""
    return SalesPerson.objects.exclude(
        get_salesperson_exclusion_q()
    ).exclude(
        user__employee_profile__role_assignments__role__role_key='sales_head',
        user__employee_profile__role_assignments__is_active=True,
    ).filter(
        user__employee_profile__role_assignments__role__role_key='rsm',
        user__employee_profile__role_assignments__is_active=True,
    ).distinct().order_by('name')


def get_eligible_salespersons_qs():
    """
    Returns SalesPersons eligible for incentive dashboards and payout management,
    excluding non-sales, test, online ledger, and inactive accounts requested by admin.
    """
    return SalesPerson.objects.exclude(get_salesperson_exclusion_q()).order_by('name')


def get_salesperson_role_type(sp):
    """Returns 'RSM' or 'ASM' based on RBAC role assignment or hierarchy."""
    if sp.user and hasattr(sp.user, 'employee_profile') and sp.user.employee_profile:
        user_roles = set(sp.user.employee_profile.role_assignments.filter(is_active=True).values_list('role__role_key', flat=True))
        if 'rsm' in user_roles or 'sales_head' in user_roles:
            return 'RSM'
        if 'asm' in user_roles or 'salesperson' in user_roles:
            return 'ASM'
    if sp.manager is not None:
        return 'ASM'
    if sp.team_members.exists():
        return 'RSM'
    return 'ASM'


class IncentiveCalculatorWelcomeView(RBACViewMixin, TemplateView):
    template_name = "incentive_calculator/welcome.html"

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        user = request.user
        if not (user.is_superuser or can(user, "incentive.view_self") or can(user, "incentive.view_team") or can(user, "incentive.view_all")):
            raise PermissionDenied("You do not have permission to access the Incentive Calculator.")
        return super().dispatch(request, *args, **kwargs)


class IncentiveCalculatorView(RBACViewMixin, TemplateView):
    template_name = 'incentive_calculator/incentive_calculator.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        user = request.user
        if not (user.is_superuser or can(user, "incentive.view_self") or can(user, "incentive.view_team") or can(user, "incentive.view_all")):
            raise PermissionDenied("You do not have permission to access the Incentive Calculator.")
        return super().dispatch(request, *args, **kwargs)


#21-8-26 kashish
class ASMIncentivePaidUnpaidView(RBACViewMixin, TemplateView):
    template_name = "incentive_calculator/asm_incentive_admin.html"
    rbac_permission = "incentive.manage_payout"

    @staticmethod
    def calculate_item_incentive(item_record, monthly_volume_total, product_incentive_rules, product_gst_lookup):
        """Calculates (incentive_amount, is_above_msp) for a single line item based on MSP and dynamic volume."""
        rule = product_incentive_rules.get(item_record.item.name.strip().lower())
        if not rule:
            return Decimal("0.00"), True

        unit_price_raw = (
            Decimal(str(item_record.amount)) / Decimal(str(item_record.quantity))
            if item_record.quantity > 0
            else Decimal("0.00")
        )
        base_tax = (
            Decimal(str(product_gst_lookup.get(item_record.item_id).tax_rate))
            if product_gst_lookup.get(item_record.item_id)
            else Decimal("0.00")
        )
        voucher_date = item_record.voucher.date if (hasattr(item_record, "voucher") and item_record.voucher) else None
        tax_rate, effective_msp = get_effective_product_tax_and_msp(
            item_record.item.name, voucher_date, base_tax, rule.msp
        )
        unit_price_with_tax = unit_price_raw * (Decimal("1") + (tax_rate / Decimal("100")))

        # Rounding logic for MSP comparison (₹1 buffer)
        comparison_price = unit_price_with_tax
        price_difference = effective_msp - unit_price_with_tax
        if Decimal("0") < price_difference <= Decimal("1.00"):
            comparison_price = effective_msp

        is_above_msp = (effective_msp == 0 or comparison_price >= effective_msp)
        if not is_above_msp:
            return Decimal("0.00"), False

        # Determine Rate
        asm_fixed_rate, _ = rule.get_effective_rates
        if rule.has_dynamic_price:
            applied_rate = (
                Decimal("4.00")
                if monthly_volume_total >= 4000
                else (Decimal("3.00") if monthly_volume_total >= 1000 else Decimal("0.00"))
            )
        else:
            applied_rate = asm_fixed_rate

        earning = (Decimal(str(item_record.quantity)) * rule.pack_size_multiplier) * applied_rate
        return earning, True

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        # --- 1. FILTERS & DATE SETUP ---
        selected_salesperson_id = self.request.GET.get("salesperson")
        reporting_month_start, reporting_month_end = resolve_date_range(self.request)
        reporting_year = reporting_month_start.year
        reporting_month = reporting_month_start.month

        allowed_salespersons = get_eligible_salespersons_qs()

        # Update base context for the template filters
        context.update({
            "start_date": reporting_month_start,
            "end_date": reporting_month_end,
            "year": reporting_year,
            "month": reporting_month,
            "salespersons": allowed_salespersons
        })

        if not selected_salesperson_id:
            return context

        target_salesperson = allowed_salespersons.filter(id=selected_salesperson_id).first()
        context["selected_salesperson"] = target_salesperson

        # --- 2. DATA LOOKUPS & RULES ---
        product_incentive_rules = {
            rule.product.name.strip().lower(): rule
            for rule in ProductIncentive.objects.select_related("product", "category").all()
        }
        product_gst_lookup = {
            price.product_id: price
            for price in ProductPrice.objects.only("product_id", "tax_rate")
        }
        blocked_customer_ids = set(
            CustomerIncentiveTrigger.objects.filter(is_enabled=False).values_list('customer_id', flat=True)
        )

        # --- 3. CURRENT MONTH PROCESSING ---
        monthly_voucher_statuses = CustomerVoucherStatus.objects.filter(
            sold_by=target_salesperson,
            voucher_type__iexact="TAX INVOICE",
            voucher_date__range=[reporting_month_start, reporting_month_end]
        ).select_related("voucher", "customer")

        voucher_id_list = list(monthly_voucher_statuses.values_list("voucher_id", flat=True))
        voucher_status_lookup = {vs.voucher_id: vs for vs in monthly_voucher_statuses}
        monthly_line_items = VoucherStockItem.objects.filter(
            voucher_id__in=voucher_id_list
        ).select_related("item", "voucher")

        # Pre-fetch payout status map to eliminate N+1 queries
        payout_records_map = {
            pr.voucher_status.voucher_id: pr
            for pr in IncentivePaymentStatus.objects.filter(voucher_status__voucher_id__in=voucher_id_list)
        }

        # Step 3a: Calculate Monthly Sheet Volume (Only items where Trigger is ON)
        current_month_dynamic_volume = Decimal("0.00")
        for item in monthly_line_items:
            rule = product_incentive_rules.get(item.item.name.strip().lower())
            voucher_status = voucher_status_lookup.get(item.voucher_id)
            if rule and rule.has_dynamic_price and voucher_status:
                if voucher_status.customer_id not in blocked_customer_ids:
                    current_month_dynamic_volume += (item.quantity * rule.pack_size_multiplier)

        # Step 3b: Build Dashboard Buckets
        sales_log_data = []
        product_breakdown_summary = {}
        category_volume_summary = {}
        grand_potential_total = Decimal("0.00")
        payout_ready_total = Decimal("0.00")
        already_paid_total = Decimal("0.00")

        for item in monthly_line_items:
            rule = product_incentive_rules.get(item.item.name.strip().lower())
            voucher_status = voucher_status_lookup.get(item.voucher_id)
            if not voucher_status:
                continue

            is_customer_paid = bool(voucher_status.is_fully_paid or voucher_status.unpaid_amount == 0)
            is_customer_trigger_on = voucher_status.customer_id not in blocked_customer_ids

            # Calculate item earning
            calculated_incentive, is_above_msp = self.calculate_item_incentive(
                item, current_month_dynamic_volume, product_incentive_rules, product_gst_lookup
            )

            payout_record = payout_records_map.get(item.voucher_id)
            is_admin_paid = bool(payout_record and payout_record.is_paid_to_asm)

            if is_customer_trigger_on:
                grand_potential_total += calculated_incentive
                if is_admin_paid:
                    already_paid_total += calculated_incentive
                elif is_customer_paid:
                    payout_ready_total += calculated_incentive

                    if rule:
                        if rule.category:
                            category_volume_summary[rule.category.name] = category_volume_summary.get(
                                rule.category.name, 0) + (item.quantity * rule.pack_size_multiplier)

                        if item.item.name not in product_breakdown_summary:
                            asm_rate, _ = rule.get_effective_rates
                            final_rate = (
                                Decimal("4.00")
                                if current_month_dynamic_volume >= 4000
                                else Decimal("3.00")
                            ) if rule.has_dynamic_price else asm_rate
                            product_breakdown_summary[item.item.name] = {
                                "incentive": Decimal("0.00"),
                                "paid_qty": Decimal("0.00"),
                                "rate": final_rate,
                                "multiplier": rule.pack_size_multiplier,
                            }

                        product_breakdown_summary[item.item.name]["incentive"] += calculated_incentive
                        product_breakdown_summary[item.item.name]["paid_qty"] += item.quantity

            if not rule or not is_above_msp:
                continue

            sales_log_data.append({
                "date": item.voucher.date,
                "customer": item.voucher.party_name,
                "voucher_id": item.voucher.id,
                "voucher_no": item.voucher.voucher_number,
                "product": item.item.name,
                "quantity": item.quantity,
                "amount": item.amount,
                "is_fully_paid": is_customer_paid,
                "is_trigger_on": is_customer_trigger_on,
                "is_above_msp": is_above_msp,
                "has_incentive": rule is not None,
                "payout_done": bool(payout_record and payout_record.is_paid_to_asm),
            })

        # --- 4. ARREARS ENGINE (ALL PREVIOUS MONTHS < REPORTING START) ---
        unpaid_past_months_list = []
        total_historical_arrears = Decimal("0.00")

        past_statuses_qs = CustomerVoucherStatus.objects.filter(
            sold_by=target_salesperson,
            voucher_type__iexact="TAX INVOICE",
            voucher_date__lt=reporting_month_start,
        ).order_by("voucher_date")

        if past_statuses_qs.exists():
            historical_voucher_ids = list(past_statuses_qs.values_list("voucher_id", flat=True))
            historical_paid_ids = set(
                IncentivePaymentStatus.objects.filter(
                    voucher_status__voucher_id__in=historical_voucher_ids,
                    is_paid_to_asm=True
                ).values_list("voucher_status__voucher_id", flat=True)
            )
            past_status_by_v_id = {vs.voucher_id: vs for vs in past_statuses_qs}
            past_items_by_month = defaultdict(list)

            for hi in VoucherStockItem.objects.filter(voucher_id__in=historical_voucher_ids).select_related("item", "voucher"):
                vs_obj = past_status_by_v_id.get(hi.voucher_id)
                if vs_obj and vs_obj.voucher_date:
                    past_items_by_month[(vs_obj.voucher_date.year, vs_obj.voucher_date.month)].append(hi)

            for yr, mo in sorted(past_items_by_month.keys()):
                month_items = past_items_by_month[(yr, mo)]
                historical_monthly_volume = sum([
                    hi.quantity * product_incentive_rules.get(hi.item.name.strip().lower()).pack_size_multiplier
                    for hi in month_items
                    if hi.item
                    and product_incentive_rules.get(hi.item.name.strip().lower())
                    and product_incentive_rules.get(hi.item.name.strip().lower()).has_dynamic_price
                    and past_status_by_v_id[hi.voucher_id].customer_id not in blocked_customer_ids
                ])

                month_unpaid_sum = Decimal("0.00")
                for hi in month_items:
                    if hi.voucher_id in historical_paid_ids:
                        continue
                    status_ref = past_status_by_v_id.get(hi.voucher_id)
                    if status_ref and status_ref.customer_id not in blocked_customer_ids:
                        earning, _ = self.calculate_item_incentive(
                            hi, historical_monthly_volume, product_incentive_rules, product_gst_lookup
                        )
                        month_unpaid_sum += earning

                if month_unpaid_sum > 0:
                    unpaid_past_months_list.append({
                        "month": date(yr, mo, 1).strftime("%b %Y"),
                        "amount": month_unpaid_sum,
                    })
                    total_historical_arrears += month_unpaid_sum

        # --- 5. FINAL CONTEXT UPDATE ---
        context.update({
            "rows": sales_log_data,
            "product_totals": product_breakdown_summary,
            "grand_potential": grand_potential_total,
            "payout_ready": payout_ready_total,
            "already_paid": already_paid_total,
            "total_sales": sum([Decimal(str(vs.voucher_amount or 0)) for vs in monthly_voucher_statuses]),
            "dynamic_group_qty": current_month_dynamic_volume,
            "dynamic_rate_used": Decimal("4.00") if current_month_dynamic_volume >= 4000 else (
                Decimal("3.00") if current_month_dynamic_volume >= 1000 else Decimal("0.00")
            ),
            "category_summary": category_volume_summary,
            "current_month_pending": max(Decimal("0.00"), grand_potential_total - payout_ready_total - already_paid_total),
            "arrears_list": unpaid_past_months_list,
            "total_arrears": total_historical_arrears,
        })
        return context

    def post(self, request, *args, **kwargs):
        action = request.POST.get("action")
        selected_salesperson_id = request.POST.get("salesperson")
        start_date_input = request.POST.get("start_date")
        end_date_input = request.POST.get("end_date")
        month_picker_input = request.POST.get("month_picker")
        voucher_id = request.POST.get("voucher_id")

        reporting_month_start, reporting_month_end = resolve_date_range(request)

        target_salesperson = None
        if selected_salesperson_id:
            target_salesperson = get_eligible_salespersons_qs().filter(id=selected_salesperson_id).first()

        def get_redirect():
            redirect_url = request.path
            params = []
            if selected_salesperson_id:
                params.append(f"salesperson={selected_salesperson_id}")
            if start_date_input and end_date_input:
                params.append(f"start_date={start_date_input}")
                params.append(f"end_date={end_date_input}")
            elif month_picker_input:
                params.append(f"month_picker={month_picker_input}")
            if params:
                redirect_url += f"?{'&'.join(params)}"
            return redirect(redirect_url)

        if not target_salesperson and action in ("bulk_pay", "bulk_unpay"):
            messages.error(request, "Please select a valid salesperson.")
            return get_redirect()

        # Load rules and lookups
        product_incentive_rules = {
            rule.product.name.strip().lower(): rule
            for rule in ProductIncentive.objects.select_related("product", "category").all()
        }
        product_gst_lookup = {
            price.product_id: price
            for price in ProductPrice.objects.only("product_id", "tax_rate")
        }
        blocked_customer_ids = set(
            CustomerIncentiveTrigger.objects.filter(is_enabled=False).values_list("customer_id", flat=True)
        )

        def compute_month_vouchers(sp):
            statuses = CustomerVoucherStatus.objects.filter(
                sold_by=sp,
                voucher_type__iexact="TAX INVOICE",
                voucher_date__range=[reporting_month_start, reporting_month_end]
            ).select_related("voucher")
            v_ids = statuses.values_list("voucher_id", flat=True)
            vs_lookup = {vs.voucher_id: vs for vs in statuses}
            line_items = VoucherStockItem.objects.filter(voucher_id__in=v_ids).select_related("item", "voucher")

            dyn_volume = Decimal("0.00")
            for item in line_items:
                rule = product_incentive_rules.get(item.item.name.strip().lower())
                vs = vs_lookup.get(item.voucher_id)
                if rule and rule.has_dynamic_price and vs:
                    if vs.customer_id not in blocked_customer_ids:
                        dyn_volume += (item.quantity * rule.pack_size_multiplier)

            v_incentives = defaultdict(Decimal)
            for item in line_items:
                vs = vs_lookup.get(item.voucher_id)
                if not vs or vs.customer_id in blocked_customer_ids:
                    continue
                inc, _ = self.calculate_item_incentive(
                    item, dyn_volume, product_incentive_rules, product_gst_lookup
                )
                v_incentives[item.voucher_id] += inc

            return statuses, vs_lookup, v_incentives, dyn_volume

        if action == "bulk_pay":
            statuses, vs_lookup, v_incentives, _ = compute_month_vouchers(target_salesperson)
            paid_count = 0
            total_amount = Decimal("0.00")

            for vs in statuses:
                is_customer_paid = bool(vs.is_fully_paid or vs.unpaid_amount == 0)
                is_trigger_on = vs.customer_id not in blocked_customer_ids
                if is_customer_paid and is_trigger_on:
                    amount = v_incentives.get(vs.voucher_id, Decimal("0.00"))
                    payout_rec = IncentivePaymentStatus.objects.filter(voucher_status=vs).first()
                    if not payout_rec:
                        IncentivePaymentStatus.objects.create(
                            voucher_status=vs,
                            is_paid_to_asm=True,
                            paid_at=timezone.now(),
                            paid_by=request.user,
                            amount_frozen=amount,
                        )
                    else:
                        payout_rec.is_paid_to_asm = True
                        if not payout_rec.paid_at:
                            payout_rec.paid_at = timezone.now()
                        if not payout_rec.paid_by:
                            payout_rec.paid_by = request.user
                        payout_rec.amount_frozen = amount
                        payout_rec.save()

                    paid_count += 1
                    total_amount += amount

            if paid_count > 0:
                messages.success(
                    request,
                    f"Bulk Payout Complete: Marked {paid_count} vouchers as PAID (Total: ₹{total_amount:,.2f}) for {target_salesperson.name}."
                )
            else:
                messages.info(
                    request,
                    f"No eligible pending vouchers to mark as PAID for {target_salesperson.name} in {reporting_month_start.strftime('%B %Y')}."
                )

        elif action == "bulk_unpay":
            statuses = CustomerVoucherStatus.objects.filter(
                sold_by=target_salesperson,
                voucher_type__iexact="TAX INVOICE",
                voucher_date__range=[reporting_month_start, reporting_month_end]
            )
            deleted_count, _ = IncentivePaymentStatus.objects.filter(
                voucher_status__in=statuses
            ).delete()
            messages.success(
                request,
                f"Bulk UNPAY Complete: Removed PAID status for {deleted_count} vouchers of {target_salesperson.name}."
            )

        elif action == "pay_single":
            if not voucher_id:
                messages.error(request, "No voucher specified.")
                return get_redirect()

            vs = CustomerVoucherStatus.objects.filter(voucher_id=voucher_id).select_related("voucher", "sold_by").first()
            if not vs:
                messages.error(request, f"Voucher record #{voucher_id} not found.")
                return get_redirect()

            sp = target_salesperson or vs.sold_by
            _, _, v_incentives, dyn_vol = compute_month_vouchers(sp) if sp else (None, None, {}, Decimal("0.00"))

            amount = v_incentives.get(vs.voucher_id)
            if amount is None:
                v_items = VoucherStockItem.objects.filter(voucher_id=vs.voucher_id).select_related("item", "voucher")
                amount = sum(
                    self.calculate_item_incentive(vi, dyn_vol, product_incentive_rules, product_gst_lookup)[0]
                    for vi in v_items
                ) if vs.customer_id not in blocked_customer_ids else Decimal("0.00")

            IncentivePaymentStatus.objects.update_or_create(
                voucher_status=vs,
                defaults={
                    "is_paid_to_asm": True,
                    "paid_at": timezone.now(),
                    "paid_by": request.user,
                    "amount_frozen": amount,
                }
            )
            v_num = vs.voucher.voucher_number if (hasattr(vs, "voucher") and vs.voucher) else vs.voucher_id
            messages.success(request, f"Voucher #{v_num} marked as PAID (₹{amount:,.2f}).")

        elif action == "unpay":
            if not voucher_id:
                messages.error(request, "No voucher specified.")
                return get_redirect()

            vs = CustomerVoucherStatus.objects.filter(voucher_id=voucher_id).select_related("voucher").first()
            deleted_count, _ = IncentivePaymentStatus.objects.filter(voucher_status__voucher_id=voucher_id).delete()
            v_num = vs.voucher.voucher_number if (vs and hasattr(vs, "voucher") and vs.voucher) else voucher_id
            messages.success(request, f"Voucher #{v_num} marked as UNPAID.")

        else:
            messages.error(request, f"Unrecognized action '{action}'.")

        return get_redirect()

class ASMIncentivePaidUnpaidView(RBACViewMixin, TemplateView):
    template_name = "incentive_calculator/asm_incentive_admin.html"
    rbac_permission = "incentive.manage_payout"

    @staticmethod
    def calculate_item_incentive(item_record, monthly_volume_total, product_incentive_rules, product_gst_lookup):
        """Calculates (incentive_amount, is_above_msp, tax_rate) for a single line item based on MSP and dynamic volume."""
        rule = product_incentive_rules.get(item_record.item.name.strip().lower())
        if not rule:
            return Decimal("0.00"), True, Decimal("18.00")

        unit_price_raw = (
            Decimal(str(item_record.amount)) / Decimal(str(item_record.quantity))
            if item_record.quantity > 0
            else Decimal("0.00")
        )
        base_tax = (
            Decimal(str(product_gst_lookup.get(item_record.item_id).tax_rate))
            if product_gst_lookup.get(item_record.item_id)
            else Decimal("0.00")
        )
        voucher_date = item_record.voucher.date if (hasattr(item_record, "voucher") and item_record.voucher) else None
        tax_rate, effective_msp = get_effective_product_tax_and_msp(
            item_record.item.name, voucher_date, base_tax, rule.msp
        )
        unit_price_with_tax = unit_price_raw * (Decimal("1") + (tax_rate / Decimal("100")))

        # Rounding logic for MSP comparison (₹1 buffer)
        comparison_price = unit_price_with_tax
        price_difference = effective_msp - unit_price_with_tax
        if Decimal("0") < price_difference <= Decimal("1.00"):
            comparison_price = effective_msp

        is_above_msp = (effective_msp == 0 or comparison_price >= effective_msp)
        if not is_above_msp:
            return Decimal("0.00"), False, tax_rate

        # Determine Rate
        asm_fixed_rate, _ = rule.get_effective_rates
        if rule.has_dynamic_price:
            applied_rate = (
                Decimal("4.00")
                if monthly_volume_total >= 4000
                else (Decimal("3.00") if monthly_volume_total >= 1000 else Decimal("0.00"))
            )
        else:
            applied_rate = asm_fixed_rate

        earning = (Decimal(str(item_record.quantity)) * rule.pack_size_multiplier) * applied_rate
        return earning, True, tax_rate

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        # --- 1. FILTERS & DATE SETUP ---
        selected_salesperson_id = self.request.GET.get("salesperson")
        reporting_month_start, reporting_month_end = resolve_date_range(self.request)
        reporting_year = reporting_month_start.year
        reporting_month = reporting_month_start.month

        allowed_salespersons = get_eligible_salespersons_qs()

        # Update base context for the template filters
        context.update({
            "start_date": reporting_month_start,
            "end_date": reporting_month_end,
            "year": reporting_year,
            "month": reporting_month,
            "salespersons": allowed_salespersons
        })

        if not selected_salesperson_id:
            return context

        target_salesperson = allowed_salespersons.filter(id=selected_salesperson_id).first()
        context["selected_salesperson"] = target_salesperson

        # --- 2. DATA LOOKUPS & RULES ---
        product_incentive_rules = {
            rule.product.name.strip().lower(): rule
            for rule in ProductIncentive.objects.select_related("product", "category").all()
        }
        product_gst_lookup = {
            price.product_id: price
            for price in ProductPrice.objects.only("product_id", "tax_rate")
        }
        blocked_customer_ids = set(
            CustomerIncentiveTrigger.objects.filter(is_enabled=False).values_list('customer_id', flat=True)
        )

        # --- 3. CURRENT MONTH PROCESSING ---
        monthly_voucher_statuses = CustomerVoucherStatus.objects.filter(
            sold_by=target_salesperson,
            voucher_type__iexact="TAX INVOICE",
            voucher_date__range=[reporting_month_start, reporting_month_end]
        ).select_related("voucher", "customer")

        voucher_id_list = list(monthly_voucher_statuses.values_list("voucher_id", flat=True))
        voucher_status_lookup = {vs.voucher_id: vs for vs in monthly_voucher_statuses}
        monthly_line_items = VoucherStockItem.objects.filter(
            voucher_id__in=voucher_id_list
        ).select_related("item", "voucher")

        # Pre-fetch payout status map to eliminate N+1 queries
        payout_records_map = {
            pr.voucher_status.voucher_id: pr
            for pr in IncentivePaymentStatus.objects.filter(voucher_status__voucher_id__in=voucher_id_list)
        }

        # Step 3a: Calculate Monthly Sheet Volume (Only items where Trigger is ON)
        current_month_dynamic_volume = Decimal("0.00")
        for item in monthly_line_items:
            rule = product_incentive_rules.get(item.item.name.strip().lower())
            voucher_status = voucher_status_lookup.get(item.voucher_id)
            if rule and rule.has_dynamic_price and voucher_status:
                if voucher_status.customer_id not in blocked_customer_ids:
                    current_month_dynamic_volume += (item.quantity * rule.pack_size_multiplier)

        # Step 3b: Build Dashboard Buckets
        sales_log_data = []
        product_breakdown_summary = {}
        category_volume_summary = {}
        grand_potential_total = Decimal("0.00")
        grand_potential_tax = Decimal("0.00")
        grand_potential_net = Decimal("0.00")
        payout_ready_total = Decimal("0.00")
        payout_ready_tax = Decimal("0.00")
        payout_ready_net = Decimal("0.00")
        already_paid_total = Decimal("0.00")
        already_paid_tax = Decimal("0.00")
        already_paid_net = Decimal("0.00")

        for item in monthly_line_items:
            rule = product_incentive_rules.get(item.item.name.strip().lower())
            voucher_status = voucher_status_lookup.get(item.voucher_id)
            if not voucher_status:
                continue

            is_customer_paid = bool(voucher_status.is_fully_paid or voucher_status.unpaid_amount == 0)
            is_customer_trigger_on = voucher_status.customer_id not in blocked_customer_ids

            # Calculate item earning & GST deduction
            calculated_incentive, is_above_msp, item_tax_rate = self.calculate_item_incentive(
                item, current_month_dynamic_volume, product_incentive_rules, product_gst_lookup
            )
            item_tax_deduct, item_net = gst_deduction(calculated_incentive, item_tax_rate)

            payout_record = payout_records_map.get(item.voucher_id)
            is_admin_paid = bool(payout_record and payout_record.is_paid_to_asm)

            if is_customer_trigger_on:
                grand_potential_total += calculated_incentive
                grand_potential_tax += item_tax_deduct
                grand_potential_net += item_net
                if is_admin_paid:
                    already_paid_total += calculated_incentive
                    already_paid_tax += item_tax_deduct
                    already_paid_net += item_net
                elif is_customer_paid:
                    payout_ready_total += calculated_incentive
                    payout_ready_tax += item_tax_deduct
                    payout_ready_net += item_net

                    if rule:
                        if rule.category:
                            category_volume_summary[rule.category.name] = category_summary_val = category_volume_summary.get(
                                rule.category.name, 0) + (item.quantity * rule.pack_size_multiplier)

                        if item.item.name not in product_breakdown_summary:
                            asm_rate, _ = rule.get_effective_rates
                            final_rate = (
                                Decimal("4.00")
                                if current_month_dynamic_volume >= 4000
                                else Decimal("3.00")
                            ) if rule.has_dynamic_price else asm_rate
                            product_breakdown_summary[item.item.name] = {
                                "incentive": Decimal("0.00"),
                                "tax_deducted": Decimal("0.00"),
                                "net_incentive": Decimal("0.00"),
                                "tax_rate": item_tax_rate,
                                "paid_qty": Decimal("0.00"),
                                "rate": final_rate,
                                "multiplier": rule.pack_size_multiplier,
                            }

                        product_breakdown_summary[item.item.name]["incentive"] += calculated_incentive
                        product_breakdown_summary[item.item.name]["tax_deducted"] += item_tax_deduct
                        product_breakdown_summary[item.item.name]["net_incentive"] += item_net
                        product_breakdown_summary[item.item.name]["tax_rate"] = item_tax_rate
                        product_breakdown_summary[item.item.name]["paid_qty"] += item.quantity

            if not rule or not is_above_msp:
                continue

            sales_log_data.append({
                "date": item.voucher.date,
                "customer": item.voucher.party_name,
                "voucher_id": item.voucher.id,
                "voucher_no": item.voucher.voucher_number,
                "product": item.item.name,
                "quantity": item.quantity,
                "amount": item.amount,
                "is_fully_paid": is_customer_paid,
                "is_trigger_on": is_customer_trigger_on,
                "is_above_msp": is_above_msp,
                "has_incentive": rule is not None,
                "payout_done": bool(payout_record and payout_record.is_paid_to_asm),
            })

        # --- 4. ARREARS ENGINE (ALL PREVIOUS MONTHS < REPORTING START) ---
        unpaid_past_months_list = []
        total_historical_arrears = Decimal("0.00")
        total_historical_arrears_net = Decimal("0.00")

        past_statuses_qs = CustomerVoucherStatus.objects.filter(
            sold_by=target_salesperson,
            voucher_type__iexact="TAX INVOICE",
            voucher_date__lt=reporting_month_start,
        ).order_by("voucher_date")

        if past_statuses_qs.exists():
            historical_voucher_ids = list(past_statuses_qs.values_list("voucher_id", flat=True))
            historical_paid_ids = set(
                IncentivePaymentStatus.objects.filter(
                    voucher_status__voucher_id__in=historical_voucher_ids,
                    is_paid_to_asm=True
                ).values_list("voucher_status__voucher_id", flat=True)
            )
            past_status_by_v_id = {vs.voucher_id: vs for vs in past_statuses_qs}
            past_items_by_month = defaultdict(list)

            for hi in VoucherStockItem.objects.filter(voucher_id__in=historical_voucher_ids).select_related("item", "voucher"):
                vs_obj = past_status_by_v_id.get(hi.voucher_id)
                if vs_obj and vs_obj.voucher_date:
                    past_items_by_month[(vs_obj.voucher_date.year, vs_obj.voucher_date.month)].append(hi)

            for yr, mo in sorted(past_items_by_month.keys()):
                month_items = past_items_by_month[(yr, mo)]
                historical_monthly_volume = sum([
                    hi.quantity * product_incentive_rules.get(hi.item.name.strip().lower()).pack_size_multiplier
                    for hi in month_items
                    if hi.item
                    and product_incentive_rules.get(hi.item.name.strip().lower())
                    and product_incentive_rules.get(hi.item.name.strip().lower()).has_dynamic_price
                    and past_status_by_v_id[hi.voucher_id].customer_id not in blocked_customer_ids
                ])

                month_unpaid_sum = Decimal("0.00")
                month_unpaid_net = Decimal("0.00")
                for hi in month_items:
                    if hi.voucher_id in historical_paid_ids:
                        continue
                    status_ref = past_status_by_v_id.get(hi.voucher_id)
                    if status_ref and status_ref.customer_id not in blocked_customer_ids:
                        earning, _, hi_tax_rate = self.calculate_item_incentive(
                            hi, historical_monthly_volume, product_incentive_rules, product_gst_lookup
                        )
                        _, hi_net = gst_deduction(earning, hi_tax_rate)
                        month_unpaid_sum += earning
                        month_unpaid_net += hi_net

                if month_unpaid_sum > 0:
                    unpaid_past_months_list.append({
                        "month": date(yr, mo, 1).strftime("%b %Y"),
                        "amount": month_unpaid_sum,
                        "net_amount": month_unpaid_net,
                    })
                    total_historical_arrears += month_unpaid_sum
                    total_historical_arrears_net += month_unpaid_net

        total_breakdown_gross = sum((p["incentive"] for p in product_breakdown_summary.values()), Decimal("0.00"))
        total_breakdown_tax = sum((p["tax_deducted"] for p in product_breakdown_summary.values()), Decimal("0.00"))
        total_breakdown_net = sum((p["net_incentive"] for p in product_breakdown_summary.values()), Decimal("0.00"))

        # --- 5. FINAL CONTEXT UPDATE ---
        context.update({
            "rows": sales_log_data,
            "product_totals": product_breakdown_summary,
            "total_breakdown_gross": total_breakdown_gross,
            "total_breakdown_tax": total_breakdown_tax,
            "total_breakdown_net": total_breakdown_net,
            "grand_potential": grand_potential_total,
            "grand_potential_tax": grand_potential_tax,
            "grand_potential_net": grand_potential_net,
            "payout_ready": payout_ready_total,
            "payout_ready_tax": payout_ready_tax,
            "payout_ready_net": payout_ready_net,
            "already_paid": already_paid_total,
            "already_paid_tax": already_paid_tax,
            "already_paid_net": already_paid_net,
            "total_sales": sum([Decimal(str(vs.voucher_amount or 0)) for vs in monthly_voucher_statuses]),
            "dynamic_group_qty": current_month_dynamic_volume,
            "dynamic_rate_used": Decimal("4.00") if current_month_dynamic_volume >= 4000 else (
                Decimal("3.00") if current_month_dynamic_volume >= 1000 else Decimal("0.00")
            ),
            "category_summary": category_volume_summary,
            "current_month_pending": max(Decimal("0.00"), grand_potential_total - payout_ready_total - already_paid_total),
            "current_month_pending_tax": max(Decimal("0.00"), grand_potential_tax - payout_ready_tax - already_paid_tax),
            "current_month_pending_net": max(Decimal("0.00"), grand_potential_net - payout_ready_net - already_paid_net),
            "arrears_list": unpaid_past_months_list,
            "total_arrears": total_historical_arrears,
            "total_arrears_net": total_historical_arrears_net,
        })
        return context

    def post(self, request, *args, **kwargs):
        action = request.POST.get("action")
        selected_salesperson_id = request.POST.get("salesperson")
        start_date_input = request.POST.get("start_date")
        end_date_input = request.POST.get("end_date")
        month_picker_input = request.POST.get("month_picker")
        voucher_id = request.POST.get("voucher_id")

        reporting_month_start, reporting_month_end = resolve_date_range(request)

        target_salesperson = None
        if selected_salesperson_id:
            target_salesperson = get_eligible_salespersons_qs().filter(id=selected_salesperson_id).first()

        def get_redirect():
            redirect_url = request.path
            params = []
            if selected_salesperson_id:
                params.append(f"salesperson={selected_salesperson_id}")
            if start_date_input and end_date_input:
                params.append(f"start_date={start_date_input}")
                params.append(f"end_date={end_date_input}")
            elif month_picker_input:
                params.append(f"month_picker={month_picker_input}")
            if params:
                redirect_url += f"?{'&'.join(params)}"
            return redirect(redirect_url)

        if not target_salesperson and action in ("bulk_pay", "bulk_unpay"):
            messages.error(request, "Please select a valid salesperson.")
            return get_redirect()

        # Load rules and lookups
        product_incentive_rules = {
            rule.product.name.strip().lower(): rule
            for rule in ProductIncentive.objects.select_related("product", "category").all()
        }
        product_gst_lookup = {
            price.product_id: price
            for price in ProductPrice.objects.only("product_id", "tax_rate")
        }
        blocked_customer_ids = set(
            CustomerIncentiveTrigger.objects.filter(is_enabled=False).values_list("customer_id", flat=True)
        )

        def compute_month_vouchers(sp):
            statuses = CustomerVoucherStatus.objects.filter(
                sold_by=sp,
                voucher_type__iexact="TAX INVOICE",
                voucher_date__range=[reporting_month_start, reporting_month_end]
            ).select_related("voucher")
            v_ids = statuses.values_list("voucher_id", flat=True)
            vs_lookup = {vs.voucher_id: vs for vs in statuses}
            line_items = VoucherStockItem.objects.filter(voucher_id__in=v_ids).select_related("item", "voucher")

            dyn_volume = Decimal("0.00")
            for item in line_items:
                rule = product_incentive_rules.get(item.item.name.strip().lower())
                vs = vs_lookup.get(item.voucher_id)
                if rule and rule.has_dynamic_price and vs:
                    if vs.customer_id not in blocked_customer_ids:
                        dyn_volume += (item.quantity * rule.pack_size_multiplier)

            v_incentives = defaultdict(Decimal)
            for item in line_items:
                vs = vs_lookup.get(item.voucher_id)
                if not vs or vs.customer_id in blocked_customer_ids:
                    continue
                inc, _, _ = self.calculate_item_incentive(
                    item, dyn_volume, product_incentive_rules, product_gst_lookup
                )
                v_incentives[item.voucher_id] += inc

            return statuses, vs_lookup, v_incentives, dyn_volume

        if action == "bulk_pay":
            statuses, vs_lookup, v_incentives, _ = compute_month_vouchers(target_salesperson)
            paid_count = 0
            total_amount = Decimal("0.00")

            for vs in statuses:
                is_customer_paid = bool(vs.is_fully_paid or vs.unpaid_amount == 0)
                is_trigger_on = vs.customer_id not in blocked_customer_ids
                if is_customer_paid and is_trigger_on:
                    amount = v_incentives.get(vs.voucher_id, Decimal("0.00"))
                    payout_rec = IncentivePaymentStatus.objects.filter(voucher_status=vs).first()
                    if not payout_rec:
                        IncentivePaymentStatus.objects.create(
                            voucher_status=vs,
                            is_paid_to_asm=True,
                            paid_at=timezone.now(),
                            paid_by=request.user,
                            amount_frozen=amount,
                        )
                    else:
                        payout_rec.is_paid_to_asm = True
                        if not payout_rec.paid_at:
                            payout_rec.paid_at = timezone.now()
                        if not payout_rec.paid_by:
                            payout_rec.paid_by = request.user
                        payout_rec.amount_frozen = amount
                        payout_rec.save()

                    paid_count += 1
                    total_amount += amount

            if paid_count > 0:
                messages.success(
                    request,
                    f"Bulk Payout Complete: Marked {paid_count} vouchers as PAID (Total: ₹{total_amount:,.2f}) for {target_salesperson.name}."
                )
            else:
                messages.info(
                    request,
                    f"No eligible pending vouchers to mark as PAID for {target_salesperson.name} in {reporting_month_start.strftime('%B %Y')}."
                )

        elif action == "bulk_unpay":
            statuses = CustomerVoucherStatus.objects.filter(
                sold_by=target_salesperson,
                voucher_type__iexact="TAX INVOICE",
                voucher_date__range=[reporting_month_start, reporting_month_end]
            )
            deleted_count, _ = IncentivePaymentStatus.objects.filter(
                voucher_status__in=statuses
            ).delete()
            messages.success(
                request,
                f"Bulk UNPAY Complete: Removed PAID status for {deleted_count} vouchers of {target_salesperson.name}."
            )

        elif action == "pay_single":
            if not voucher_id:
                messages.error(request, "No voucher specified.")
                return get_redirect()

            vs = CustomerVoucherStatus.objects.filter(voucher_id=voucher_id).select_related("voucher", "sold_by").first()
            if not vs:
                messages.error(request, f"Voucher record #{voucher_id} not found.")
                return get_redirect()

            sp = target_salesperson or vs.sold_by
            _, _, v_incentives, dyn_vol = compute_month_vouchers(sp) if sp else (None, None, {}, Decimal("0.00"))

            amount = v_incentives.get(vs.voucher_id)
            if amount is None:
                v_items = VoucherStockItem.objects.filter(voucher_id=vs.voucher_id).select_related("item", "voucher")
                amount = sum(
                    self.calculate_item_incentive(vi, dyn_vol, product_incentive_rules, product_gst_lookup)[0]
                    for vi in v_items
                ) if vs.customer_id not in blocked_customer_ids else Decimal("0.00")

            IncentivePaymentStatus.objects.update_or_create(
                voucher_status=vs,
                defaults={
                    "is_paid_to_asm": True,
                    "paid_at": timezone.now(),
                    "paid_by": request.user,
                    "amount_frozen": amount,
                }
            )
            v_num = vs.voucher.voucher_number if (hasattr(vs, "voucher") and vs.voucher) else vs.voucher_id
            messages.success(request, f"Voucher #{v_num} marked as PAID (₹{amount:,.2f}).")

        elif action == "unpay":
            if not voucher_id:
                messages.error(request, "No voucher specified.")
                return get_redirect()

            vs = CustomerVoucherStatus.objects.filter(voucher_id=voucher_id).select_related("voucher").first()
            deleted_count, _ = IncentivePaymentStatus.objects.filter(voucher_status__voucher_id=voucher_id).delete()
            v_num = vs.voucher.voucher_number if (vs and hasattr(vs, "voucher") and vs.voucher) else voucher_id
            messages.success(request, f"Voucher #{v_num} marked as UNPAID.")

        else:
            messages.error(request, f"Unrecognized action '{action}'.")

        return get_redirect()

def resolve_date_range(request):
    """Resolves (start_date, end_date) from start_date/end_date or month_picker GET params, defaulting to current month."""
    start_param = request.GET.get("start_date")
    end_param = request.GET.get("end_date")
    month_picker = request.GET.get("month_picker")
    today = date.today()

    if start_param and end_param:
        try:
            s_date = datetime.strptime(start_param, "%Y-%m-%d").date()
            e_date = datetime.strptime(end_param, "%Y-%m-%d").date()
            return (s_date, e_date) if s_date <= e_date else (e_date, s_date)
        except (ValueError, TypeError):
            pass

    if month_picker:
        try:
            y, m = map(int, month_picker.split("-"))
            return date(y, m, 1), date(y, m, monthrange(y, m)[1])
        except (ValueError, TypeError):
            pass

    return date(today.year, today.month, 1), date(today.year, today.month, monthrange(today.year, today.month)[1])


#21-8-26 kashish
class SalesHeadDashboardView(RBACViewMixin, TemplateView):
    template_name = "incentive_calculator/sales_head_dashboard.html"
    rbac_permission = "incentive.view_all"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        # 1. DATE AND CALENDAR SETUP
        month_start_date, month_end_date = resolve_date_range(self.request)

        context.update({
            "start_date": month_start_date,
            "end_date": month_end_date,
            "month_picker": f"{month_start_date.year}-{month_start_date.month:02d}",
            "display_month": f"{month_start_date.strftime('%d %b %Y')} - {month_end_date.strftime('%d %b %Y')}"
        })

        # 2. CONFIGURATION & PRE-LOADING RULES
        # Dynamically resolve Sales Head via RBAC
        sh_profile = get_sales_head_profile()
        sales_head_id = sh_profile.id if sh_profile else None
        sales_head_name = sh_profile.name if sh_profile else "Sales Head"

        # Get IDs of customers where incentives are disabled (Trigger: OFF)
        blocked_customer_ids = set(
            CustomerIncentiveTrigger.objects.filter(is_enabled=False).values_list('customer_id', flat=True)
        )

        # Create a map of product names to their incentive rules for fast lookup
        product_rule_lookup = {
            rule.product.name.strip().lower(): rule
            for rule in ProductIncentive.objects.select_related("product", "category").all()
        }

        product_price_lookup = {
            pp.product_id: pp
            for pp in ProductPrice.objects.only(
                "product_id",
                "tax_rate"
            )
        }

        # 3. FETCH VOUCHERS AND LINE ITEMS (Scoped to active RBAC sales roles)
        eligible_salesperson_ids = SalesPerson.objects.exclude(
            get_salesperson_exclusion_q()
        ).filter(
            user__employee_profile__role_assignments__role__role_key__in=['rsm', 'asm', 'salesperson'],
            user__employee_profile__role_assignments__is_active=True,
        ).values_list('id', flat=True).distinct()

        monthly_voucher_statuses = CustomerVoucherStatus.objects.filter(
            voucher_type__iexact="TAX INVOICE",
            voucher_date__range=[month_start_date, month_end_date],
            sold_by_id__in=eligible_salesperson_ids,
        ).select_related('sold_by', 'sold_by__manager', 'customer', 'voucher')

        voucher_id_list = monthly_voucher_statuses.values_list('voucher_id', flat=True)
        all_line_items = VoucherStockItem.objects.filter(
            voucher_id__in=voucher_id_list
        ).select_related('item', 'voucher')

        # Map voucher IDs to their status objects for easy access inside the item loop
        voucher_status_lookup = {vs.voucher_id: vs for vs in monthly_voucher_statuses}

        # ------------------------------------------------------------------
        # PASS 1: CALCULATE TOTAL REVENUE & SHEET VOLUME PER SALESPERSON
        # ------------------------------------------------------------------
        salesperson_monthly_revenue = defaultdict(Decimal)
        salesperson_dynamic_volume = defaultdict(Decimal)  # Used for Sheets (3/4 rate logic)

        # Calculate revenue (Uses voucher_amount once per voucher)
        for status in monthly_voucher_statuses:
            if status.sold_by_id and status.sold_by_id != sales_head_id:
                salesperson_monthly_revenue[status.sold_by.id] += Decimal(str(status.voucher_amount or 0))

        # Calculate dynamic sheet volume
        for item in all_line_items:

            status = voucher_status_lookup.get(item.voucher_id)
            if not status or not status.sold_by_id or status.sold_by_id == sales_head_id:
                continue

            rule = product_rule_lookup.get(item.item.name.strip().lower())
            is_customer_trigger_on = status.customer_id not in blocked_customer_ids

            if rule and rule.has_dynamic_price and is_customer_trigger_on:
                salesperson_dynamic_volume[status.sold_by.id] += Decimal(str(item.quantity)) * rule.pack_size_multiplier

        # ------------------------------------------------------------------
        # PASS 2: CALCULATE TEAM OVERRIDES & STATUS BUCKETS
        # ------------------------------------------------------------------
        team_performance_report = {}
        company_category_summary = {}
        summary_totals = {
            "potential": Decimal("0"),
            "potential_tax": Decimal("0"),
            "potential_net": Decimal("0"),
            "disbursed": Decimal("0"),
            "disbursed_net": Decimal("0"),
            "payable": Decimal("0"),
            "payable_tax": Decimal("0"),
            "payable_net": Decimal("0"),
            "pending": Decimal("0"),
            "pending_tax": Decimal("0"),
            "pending_net": Decimal("0"),
            "blocked": Decimal("0"),
            "blocked_net": Decimal("0"),
        }
        sh_admin_paid_v_ids = set(
            IncentivePaymentStatus.objects.filter(
                voucher_status__voucher_id__in=list(voucher_status_lookup.keys()),
                is_paid_to_sh=True,
            ).values_list("voucher_status__voucher_id", flat=True)
        )

        for item in all_line_items:
            status = voucher_status_lookup.get(item.voucher_id)
            if not status or not status.sold_by_id or status.sold_by_id == sales_head_id:
                continue

            salesperson = status.sold_by
            role_type = get_salesperson_role_type(salesperson)
            is_rsm = (role_type == "RSM")
            is_asm = not is_rsm

            # Initialize report entry for this salesperson
            if salesperson.id not in team_performance_report:
                required_target = 200000 if is_asm else 500000
                team_performance_report[salesperson.id] = {
                    "name": salesperson.name,
                    "role": role_type,
                    "rev": salesperson_monthly_revenue[salesperson.id],
                    "target": required_target,
                    "paid": Decimal("0"), "paid_net": Decimal("0"),
                    "pending": Decimal("0"), "pending_net": Decimal("0"),
                    "blocked": Decimal("0"), "blocked_net": Decimal("0"),
                    "combined_gross": Decimal("0"), "combined_net": Decimal("0"),
                    "asm_earned": Decimal("0"), "asm_earned_net": Decimal("0"),
                    "cats": {}, "items": []
                }

            rule = product_rule_lookup.get(item.item.name.strip().lower())
            if not rule:
                continue

            # Check Status Flags
            is_customer_trigger_on = status.customer_id not in blocked_customer_ids
            is_invoice_paid = bool(status.is_fully_paid or status.unpaid_amount == 0)

            # ----------------------------------------------------
            # MSP Calculation
            # ----------------------------------------------------

            # Price excluding GST
            unit_price_ex = (
                Decimal(str(item.amount)) / Decimal(str(item.quantity))
                if item.quantity > 0
                else Decimal("0")
            )

            # GST % & Effective MSP
            product_price = product_price_lookup.get(item.item_id)
            base_tax = Decimal(str(product_price.tax_rate)) if product_price else Decimal("0")
            voucher_date = status.voucher_date if status else (item.voucher.date if (hasattr(item, 'voucher') and item.voucher) else None)
            tax_rate, effective_msp = get_effective_product_tax_and_msp(
                item.item.name, voucher_date, base_tax, rule.msp
            )

            # Selling price including GST
            unit_price_inc = unit_price_ex * (
                    Decimal("1") + (tax_rate / Decimal("100"))
            )

            comparison_price = unit_price_inc

            difference = effective_msp - unit_price_inc

            if Decimal("0") < difference <= Decimal("1.00"):
                comparison_price = effective_msp

            is_above_msp = (
                    effective_msp == 0 or
                    comparison_price >= effective_msp
            )
            if not is_above_msp:
                continue

            # Update Category Summary
            cat_name = rule.category.name if rule.category else "Other"
            company_category_summary[cat_name] = company_category_summary.get(cat_name, 0) + int(item.quantity)
            team_performance_report[salesperson.id]["cats"][cat_name] = team_performance_report[salesperson.id][
                                                                            "cats"].get(cat_name, 0) + int(
                item.quantity)

            # Resolve Rates
            asm_base_rate, rsm_cascade_rate = rule.get_effective_rates

            # Dynamic Rate (Sheets logic: 3000 -> 4, 500 -> 3)
            if rule.has_dynamic_price:
                vol = salesperson_dynamic_volume[salesperson.id]
                if vol < 1000:
                    active_asm_rate = Decimal("0.00")
                elif vol < 4000:
                    active_asm_rate = Decimal("3.00")
                else:
                    active_asm_rate = Decimal("4.00")
            else:
                active_asm_rate = asm_base_rate

            quantity_with_multiplier = Decimal(str(item.quantity)) * rule.pack_size_multiplier

            # ASM Earnings (Gross & Net)
            asm_incentive_amount = (
                quantity_with_multiplier * active_asm_rate
                if is_above_msp
                else Decimal("0")
            )
            asm_tax_deducted, asm_net_amount = gst_deduction(asm_incentive_amount, tax_rate)
            team_performance_report[salesperson.id]["asm_earned"] += asm_incentive_amount
            team_performance_report[salesperson.id]["asm_earned_net"] += asm_net_amount

            # Sales Head Override Resolution
            sales_head_override_amount = Decimal("0")
            monthly_revenue_total = salesperson_monthly_revenue[salesperson.id]

            # Qualifier: Must hit Revenue Target AND MSRP
            if (
                    monthly_revenue_total >= team_performance_report[salesperson.id]["target"]
                    and is_above_msp
            ):
                if is_rsm:
                    # RSM Sale: SH gets ₹1 for Sheets, else full RSM Cascade
                    sales_head_override_amount = quantity_with_multiplier * (
                        Decimal("1.00") if rule.has_dynamic_price else rsm_cascade_rate)
                else:
                    # ASM Sale: SH gets ₹1 for Sheets (if vol > 1000), else 50% of RSM Cascade
                    if rule.has_dynamic_price:
                        sales_head_override_amount = quantity_with_multiplier * Decimal("1.00") if vol >= 1000 else Decimal("0.00")
                    else:
                        sales_head_override_amount = quantity_with_multiplier * (rsm_cascade_rate * Decimal('0.5'))

            sh_tax_deducted, sh_net_override = gst_deduction(sales_head_override_amount, tax_rate)

            sh_target = team_performance_report[salesperson.id]["target"]
            zero_reason = ""
            if sales_head_override_amount == 0:
                if monthly_revenue_total < sh_target:
                    zero_reason = f"Target Not Met (₹{monthly_revenue_total:,.0f} / ₹{sh_target:,.0f})"
                elif not is_rsm and rule.has_dynamic_price and vol < 1000:
                    zero_reason = f"Sheets Vol < 1000 ({int(vol)}/1000)"
                elif rsm_cascade_rate == 0:
                    zero_reason = "Category Rate ₹0"
                else:
                    zero_reason = "No Override"

            # Sort into Disbursed, Payable, Pending, or Blocked Buckets
            summary_totals["potential"] += sales_head_override_amount
            summary_totals["potential_tax"] += sh_tax_deducted
            summary_totals["potential_net"] += sh_net_override
            is_admin_paid = status.voucher_id in sh_admin_paid_v_ids
            row_status = "green"

            if not is_customer_trigger_on:
                summary_totals["blocked"] += sales_head_override_amount
                summary_totals["blocked_net"] += sh_net_override
                team_performance_report[salesperson.id]["blocked"] += sales_head_override_amount
                team_performance_report[salesperson.id]["blocked_net"] += sh_net_override
                row_status = "blocked"
            elif is_admin_paid:
                summary_totals["disbursed"] += sales_head_override_amount
                summary_totals["disbursed_net"] += sh_net_override
                team_performance_report[salesperson.id]["paid"] += sales_head_override_amount
                team_performance_report[salesperson.id]["paid_net"] += sh_net_override
                team_performance_report[salesperson.id]["combined_gross"] += sales_head_override_amount
                team_performance_report[salesperson.id]["combined_net"] += sh_net_override
                row_status = "admin_paid"
            elif is_invoice_paid:
                summary_totals["payable"] += sales_head_override_amount
                summary_totals["payable_tax"] += sh_tax_deducted
                summary_totals["payable_net"] += sh_net_override
                team_performance_report[salesperson.id]["paid"] += sales_head_override_amount
                team_performance_report[salesperson.id]["paid_net"] += sh_net_override
                team_performance_report[salesperson.id]["combined_gross"] += sales_head_override_amount
                team_performance_report[salesperson.id]["combined_net"] += sh_net_override
                row_status = "payable"
            else:
                summary_totals["pending"] += sales_head_override_amount
                summary_totals["pending_tax"] += sh_tax_deducted
                summary_totals["pending_net"] += sh_net_override
                team_performance_report[salesperson.id]["pending"] += sales_head_override_amount
                team_performance_report[salesperson.id]["pending_net"] += sh_net_override
                team_performance_report[salesperson.id]["combined_gross"] += sales_head_override_amount
                team_performance_report[salesperson.id]["combined_net"] += sh_net_override
                row_status = "pending"

            # Add individual row to the table
            team_performance_report[salesperson.id]["items"].append({
                "date": status.voucher_date,
                "customer": status.customer.name,
                "voucher_no": status.voucher.voucher_number if status.voucher else status.voucher_id,
                "trigger": is_customer_trigger_on,
                "product": item.item.name,
                "qty": item.quantity,
                "tax_rate": tax_rate,
                "asm": asm_incentive_amount,
                "asm_net": asm_net_amount,
                "head": sales_head_override_amount,
                "head_tax": sh_tax_deducted,
                "head_net": sh_net_override,
                "status": row_status,
                "is_admin_paid": is_admin_paid,
                "zero_reason": zero_reason,
            })

        # ------------------------------------------------------------------
        # PASS 3: PREVIOUS MONTHS UNPAID ARREARS (ALL MONTHS < START DATE)
        # ------------------------------------------------------------------
        sh_arrears_list = []
        total_sh_arrears = Decimal("0.00")
        total_sh_arrears_net = Decimal("0.00")

        past_sh_statuses = CustomerVoucherStatus.objects.filter(
            voucher_type__iexact="TAX INVOICE",
            voucher_date__lt=month_start_date,
            sold_by_id__in=eligible_salesperson_ids,
        ).select_related("sold_by", "sold_by__manager")

        if past_sh_statuses.exists():
            past_sh_v_ids = list(past_sh_statuses.values_list("voucher_id", flat=True))
            paid_past_sh_v_ids = set(
                IncentivePaymentStatus.objects.filter(
                    voucher_status__voucher_id__in=past_sh_v_ids,
                    is_paid_to_sh=True,
                ).values_list("voucher_status__voucher_id", flat=True)
            )
            past_sh_status_map = {vs.voucher_id: vs for vs in past_sh_statuses}
            past_sp_rev = defaultdict(Decimal)
            past_sp_vol = defaultdict(Decimal)
            past_items_by_month = defaultdict(list)

            for vs in past_sh_statuses:
                if vs.sold_by_id and vs.sold_by_id != sales_head_id and vs.voucher_date:
                    past_sp_rev[(vs.sold_by_id, vs.voucher_date.year, vs.voucher_date.month)] += Decimal(str(vs.voucher_amount or 0))

            for pi in VoucherStockItem.objects.filter(voucher_id__in=past_sh_v_ids).select_related("item", "voucher"):
                vs = past_sh_status_map.get(pi.voucher_id)
                if not vs or not vs.sold_by_id or vs.sold_by_id == sales_head_id or not vs.voucher_date:
                    continue
                ym = (vs.voucher_date.year, vs.voucher_date.month)
                past_items_by_month[ym].append(pi)
                rule = product_rule_lookup.get(pi.item.name.strip().lower()) if pi.item else None
                if rule and rule.has_dynamic_price and vs.customer_id not in blocked_customer_ids:
                    past_sp_vol[(vs.sold_by_id, ym[0], ym[1])] += Decimal(str(pi.quantity)) * rule.pack_size_multiplier

            for yr, mo in sorted(past_items_by_month.keys()):
                month_arrears_gross = Decimal("0.00")
                month_arrears_net = Decimal("0.00")
                for pi in past_items_by_month[(yr, mo)]:
                    if pi.voucher_id in paid_past_sh_v_ids:
                        continue
                    vs = past_sh_status_map[pi.voucher_id]
                    if vs.customer_id in blocked_customer_ids:
                        continue
                    rule = product_rule_lookup.get(pi.item.name.strip().lower()) if pi.item else None
                    if not rule:
                        continue

                    sp = vs.sold_by
                    role_type = get_salesperson_role_type(sp)
                    is_rsm_sp = (role_type == "RSM")
                    target_amt = 500000 if is_rsm_sp else 200000
                    if past_sp_rev[(sp.id, yr, mo)] < target_amt:
                        continue

                    unit_price_ex = (Decimal(str(pi.amount)) / Decimal(str(pi.quantity))) if pi.quantity > 0 else Decimal("0")
                    pp = product_price_lookup.get(pi.item_id)
                    base_tax = Decimal(str(pp.tax_rate)) if pp else Decimal("0")
                    v_date = vs.voucher_date or (pi.voucher.date if pi.voucher else None)
                    t_rate, eff_msp = get_effective_product_tax_and_msp(pi.item.name, v_date, base_tax, rule.msp)
                    unit_price_inc = unit_price_ex * (Decimal("1") + (t_rate / Decimal("100")))
                    comp_price = eff_msp if Decimal("0") < (eff_msp - unit_price_inc) <= Decimal("1.00") else unit_price_inc
                    if not (eff_msp == 0 or comp_price >= eff_msp):
                        continue

                    _, rsm_cascade = rule.get_effective_rates
                    qty_mult = Decimal(str(pi.quantity)) * rule.pack_size_multiplier
                    vol = past_sp_vol[(sp.id, yr, mo)]
                    if is_rsm_sp:
                        sh_amt = qty_mult * (Decimal("1.00") if rule.has_dynamic_price else rsm_cascade)
                    else:
                        if rule.has_dynamic_price:
                            sh_amt = qty_mult * Decimal("1.00") if vol >= 1000 else Decimal("0.00")
                        else:
                            sh_amt = qty_mult * (rsm_cascade * Decimal("0.5"))

                    sh_tax, sh_net = gst_deduction(sh_amt, t_rate)
                    month_arrears_gross += sh_amt
                    month_arrears_net += sh_net

                if month_arrears_gross > 0:
                    sh_arrears_list.append({
                        "month": date(yr, mo, 1).strftime("%b %Y"),
                        "amount": month_arrears_gross,
                        "net_amount": month_arrears_net,
                    })
                    total_sh_arrears += month_arrears_gross
                    total_sh_arrears_net += month_arrears_net

        summary_totals["arrears_gross"] = total_sh_arrears
        summary_totals["arrears_net"] = total_sh_arrears_net
        summary_totals["potential_with_arrears"] = summary_totals["potential"] + total_sh_arrears
        summary_totals["potential_with_arrears_net"] = summary_totals["potential_net"] + total_sh_arrears_net

        # Final Context Update
        context.update({
            "report": team_performance_report.values(),
            "totals": summary_totals,
            "cats": company_category_summary,
            "sh_name": sales_head_name,
            "arrears_list": sh_arrears_list,
            "total_arrears_amount": total_sh_arrears,
            "total_arrears_net": total_sh_arrears_net,
        })
        return context


#21-08-26 kashish
class RSMTeamIncentiveDashboardView(RBACViewMixin, TemplateView):
    template_name = "incentive_calculator/rsm_team_dashboard.html"

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        user = request.user
        if not (user.is_superuser or can(user, "incentive.view_all") or can(user, "incentive.view_team")):
            raise PermissionDenied("You do not have permission to view the RSM Team Dashboard.")
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        logged_in_user = self.request.user

        # Find the SalesPerson profile linked to the logged-in user
        user_sp_profile = SalesPerson.objects.filter(user=logged_in_user).first()

        # Check if user has organization-wide incentive access (Admin, Sales Head, Business Manager, Accounts, Operations)
        is_privileged_user = (
            logged_in_user.is_superuser or
            can(logged_in_user, "incentive.view_all")
        )

        # ---------------------------------------------------------
        # IDENTITY & DROPDOWN LOGIC (Pure RBAC)
        # ---------------------------------------------------------
        all_rsms = get_rsm_salespersons_qs()

        if is_privileged_user:
            # Admins/Sales Heads/Accounts can see any RSM in the organization
            allowed_rsms = all_rsms
        elif user_sp_profile and all_rsms.filter(id=user_sp_profile.id).exists():
            # If an RSM logs in, they can ONLY see their own name in the dropdown
            allowed_rsms = all_rsms.filter(id=user_sp_profile.id)
        else:
            # Access denied for everyone else
            allowed_rsms = SalesPerson.objects.none()

        ctx["rsms"] = allowed_rsms

        # ---------------------------------------------------------
        # DATA SELECTION & DATE SETUP
        # ---------------------------------------------------------
        start_date, end_date = resolve_date_range(self.request)
        ctx.update({
            "start_date": start_date,
            "end_date": end_date,
            "year": start_date.year,
            "month": start_date.month,
        })

        rsm_id = self.request.GET.get("rsm")
        has_date_filter = bool(
            (self.request.GET.get("start_date") and self.request.GET.get("end_date"))
            or self.request.GET.get("month_picker")
        )

        # If it's a regular RSM, force the ID to be their own ID
        if not is_privileged_user:
            rsm_id = user_sp_profile.id if user_sp_profile else None

        if not rsm_id or (is_privileged_user and not has_date_filter and not self.request.GET.get("rsm")):
            return ctx

        # Security check: Ensure the requested ID is within the allowed list
        if not allowed_rsms.filter(id=rsm_id).exists():
            return ctx

        rsm_user = get_object_or_404(SalesPerson, id=rsm_id)
        ctx.update({"selected_rsm": rsm_user})

        # Fetch Rules and MSP Lookups
        disabled_customer_ids = set(
            CustomerIncentiveTrigger.objects.filter(is_enabled=False).values_list('customer_id', flat=True)
        )
        incentive_rules = {cfg.product.name.strip().lower(): cfg for cfg in
                           ProductIncentive.objects.select_related("product", "category").all()}
        product_price_lookup = {
            pp.product_id: pp for pp in ProductPrice.objects.only("product_id", "tax_rate")
        }

        # ---------------------------------------------------------
        # CALCULATION ENGINE (TEAM BREAKDOWN)
        # ---------------------------------------------------------
        team_report = []
        team_category_summary = {}
        grand_rsm_disbursed = Decimal("0.00")
        grand_rsm_disbursed_net = Decimal("0.00")
        grand_rsm_paid = Decimal("0.00")
        grand_rsm_paid_net = Decimal("0.00")
        grand_rsm_pending = Decimal("0.00")
        grand_rsm_pending_net = Decimal("0.00")
        grand_rsm_triggered_off = Decimal("0.00")
        grand_rsm_triggered_off_net = Decimal("0.00")

        # Loop through ASMs that report to this RSM
        for asm in rsm_user.team_members.all():
            all_vouchers = CustomerVoucherStatus.objects.filter(
                sold_by=asm, voucher_type__iexact="TAX INVOICE",
                voucher_date__range=[start_date, end_date]
            ).select_related('voucher')
            rsm_admin_paid_v_ids = set(
                IncentivePaymentStatus.objects.filter(
                    voucher_status__in=all_vouchers,
                    is_paid_to_rsm=True,
                ).values_list("voucher_status__voucher_id", flat=True)
            )

            asm_total_sheets_vol = Decimal("0.00")
            asm_category_summary = {}
            temp_item_list = []

            for vs in all_vouchers:
                is_trigger_on = vs.customer_id not in disabled_customer_ids
                is_paid = bool(vs.is_fully_paid or vs.unpaid_amount == 0)
                items = VoucherStockItem.objects.filter(voucher=vs.voucher).select_related('item', 'voucher')

                for si in items:
                    cfg = incentive_rules.get(si.item.name.strip().lower())
                    if cfg:
                        true_qty = Decimal(str(si.quantity)) * cfg.pack_size_multiplier
                        if cfg.has_dynamic_price and is_trigger_on:
                            asm_total_sheets_vol += true_qty

                        if cfg.category:
                            cat_name = cfg.category.name
                            asm_category_summary[cat_name] = asm_category_summary.get(cat_name, 0) + int(si.quantity)
                            team_category_summary[cat_name] = team_category_summary.get(cat_name, 0) + int(si.quantity)

                        temp_item_list.append({
                            'si': si, 'cfg': cfg, 'true_qty': true_qty, 'is_paid': is_paid,
                            'is_trigger_on': is_trigger_on
                        })

            # TIERED RATE LOGIC (MATCHING ASM DASHBOARD)
            rsm_sheet_rate = Decimal("1.00") if asm_total_sheets_vol >= 1000 else Decimal("0.00")
            if asm_total_sheets_vol < 1000:
                asm_m_rate = Decimal("0.00")
            elif asm_total_sheets_vol < 4000:
                asm_m_rate = Decimal("3.00")
            else:
                asm_m_rate = Decimal("4.00")

            asm_paid, asm_pending, asm_triggered_off = Decimal('0'), Decimal('0'), Decimal('0')
            asm_paid_net, asm_pending_net, asm_triggered_off_net = Decimal('0'), Decimal('0'), Decimal('0')
            rsm_disbursed, rsm_disbursed_net = Decimal('0'), Decimal('0')
            rsm_from_asm_paid, rsm_from_asm_pending, rsm_triggered_off = Decimal('0'), Decimal('0'), Decimal('0')
            rsm_from_asm_paid_net, rsm_from_asm_pending_net, rsm_triggered_off_net = Decimal('0'), Decimal('0'), Decimal('0')
            detailed_products = []

            for entry in temp_item_list:
                si, cfg, t_qty, is_paid, is_trigger_on = entry['si'], entry['cfg'], entry['true_qty'], entry['is_paid'], \
                entry['is_trigger_on']
                is_admin_paid = si.voucher_id in rsm_admin_paid_v_ids

                # MSP Calculation
                unit_price_ex = Decimal(str(si.amount)) / Decimal(str(si.quantity)) if si.quantity > 0 else Decimal("0")
                prod_price_meta = product_price_lookup.get(si.item_id)
                base_tax = Decimal(str(prod_price_meta.tax_rate)) if prod_price_meta else Decimal("0")
                voucher_date = si.voucher.date if (hasattr(si, 'voucher') and si.voucher) else None
                tax_rate, effective_msp = get_effective_product_tax_and_msp(
                    si.item.name, voucher_date, base_tax, cfg.msp
                )
                unit_price_inc = unit_price_ex * (Decimal("1") + tax_rate / Decimal("100"))

                # Robust rounding for MSP comparison
                comparison_price = unit_price_inc
                difference = effective_msp - unit_price_inc
                if Decimal("0") < difference <= Decimal("1.00"):
                    comparison_price = effective_msp

                is_above_msp = (effective_msp == 0 or comparison_price >= effective_msp)
                if not is_above_msp:
                    continue

                # Final Row Math
                asm_base, rsm_base = cfg.get_effective_rates
                final_asm_rate = asm_m_rate if cfg.has_dynamic_price else asm_base
                final_rsm_rate = rsm_sheet_rate if cfg.has_dynamic_price else rsm_base

                asm_val = (t_qty * final_asm_rate) if is_above_msp else Decimal("0.00")
                rsm_val = (t_qty * final_rsm_rate) if is_above_msp else Decimal("0.00")

                asm_tax_deduct, asm_net_val = gst_deduction(asm_val, tax_rate)
                rsm_tax_deduct, rsm_net_val = gst_deduction(rsm_val, tax_rate)

                if not is_trigger_on:
                    asm_triggered_off += asm_val
                    asm_triggered_off_net += asm_net_val
                    rsm_triggered_off += rsm_val
                    rsm_triggered_off_net += rsm_net_val
                elif is_admin_paid:
                    asm_paid += asm_val
                    asm_paid_net += asm_net_val
                    rsm_disbursed += rsm_val
                    rsm_disbursed_net += rsm_net_val
                elif is_paid:
                    asm_paid += asm_val
                    asm_paid_net += asm_net_val
                    rsm_from_asm_paid += rsm_val
                    rsm_from_asm_paid_net += rsm_net_val
                else:
                    asm_pending += asm_val
                    asm_pending_net += asm_net_val
                    rsm_from_asm_pending += rsm_val
                    rsm_from_asm_pending_net += rsm_net_val

                rsm_zero_reason = ""
                if rsm_val == 0:
                    if cfg.has_dynamic_price and asm_total_sheets_vol < 1000:
                        rsm_zero_reason = f"Sheets Vol < 1000 ({int(asm_total_sheets_vol)}/1000)"
                    elif final_rsm_rate == 0:
                        rsm_zero_reason = "RSM Rate ₹0"
                    else:
                        rsm_zero_reason = "No Incentive"

                detailed_products.append({
                    'date': si.voucher.date if si.voucher else None,
                    'customer': si.voucher.party_name if si.voucher else '-',
                    'voucher_no': si.voucher.voucher_number if si.voucher else '-',
                    'name': si.item.name, 'qty': si.quantity, 'true_qty': t_qty,
                    'tax_rate': tax_rate,
                    'asm_incentive': asm_val, 'asm_net': asm_net_val,
                    'rsm_incentive': rsm_val, 'rsm_tax': rsm_tax_deduct, 'rsm_net': rsm_net_val,
                    'is_sheet': cfg.has_dynamic_price, 'is_paid': is_paid, 'is_admin_paid': is_admin_paid, 'is_trigger_on': is_trigger_on,
                    'zero_reason': rsm_zero_reason,
                })

            if detailed_products:
                team_report.append({
                    'asm_name': asm.name, 'total_sheets': asm_total_sheets_vol,
                    'asm_paid': asm_paid, 'asm_paid_net': asm_paid_net,
                    'asm_pending': asm_pending, 'asm_pending_net': asm_pending_net,
                    'rsm_disbursed': rsm_disbursed, 'rsm_disbursed_net': rsm_disbursed_net,
                    'rsm_paid': rsm_from_asm_paid, 'rsm_paid_net': rsm_from_asm_paid_net,
                    'rsm_pending': rsm_from_asm_pending, 'rsm_pending_net': rsm_from_asm_pending_net,
                    'items': detailed_products, 'asm_categories': asm_category_summary,
                    'asm_triggered_off': asm_triggered_off, 'asm_triggered_off_net': asm_triggered_off_net,
                    'rsm_triggered_off': rsm_triggered_off, 'rsm_triggered_off_net': rsm_triggered_off_net,
                })
                grand_rsm_disbursed += rsm_disbursed
                grand_rsm_disbursed_net += rsm_disbursed_net
                grand_rsm_paid += rsm_from_asm_paid
                grand_rsm_paid_net += rsm_from_asm_paid_net
                grand_rsm_pending += rsm_from_asm_pending
                grand_rsm_pending_net += rsm_from_asm_pending_net
                grand_rsm_triggered_off += rsm_triggered_off
                grand_rsm_triggered_off_net += rsm_triggered_off_net

        # ---------------------------------------------------------
        # PAST MONTHS UNPAID ARREARS (ALL MONTHS < START DATE)
        # ---------------------------------------------------------
        rsm_arrears_list = []
        total_rsm_arrears = Decimal("0.00")
        total_rsm_arrears_net = Decimal("0.00")

        team_asm_ids = list(rsm_user.team_members.values_list("id", flat=True))
        if team_asm_ids:
            past_rsm_statuses = CustomerVoucherStatus.objects.filter(
                sold_by_id__in=team_asm_ids,
                voucher_type__iexact="TAX INVOICE",
                voucher_date__lt=start_date,
            )
            if past_rsm_statuses.exists():
                past_rsm_v_ids = list(past_rsm_statuses.values_list("voucher_id", flat=True))
                paid_past_rsm_v_ids = set(
                    IncentivePaymentStatus.objects.filter(
                        voucher_status__voucher_id__in=past_rsm_v_ids,
                        is_paid_to_rsm=True,
                    ).values_list("voucher_status__voucher_id", flat=True)
                )
                past_rsm_status_map = {vs.voucher_id: vs for vs in past_rsm_statuses}
                past_asm_vol = defaultdict(Decimal)
                past_rsm_items_by_month = defaultdict(list)

                for pi in VoucherStockItem.objects.filter(voucher_id__in=past_rsm_v_ids).select_related("item", "voucher"):
                    vs = past_rsm_status_map.get(pi.voucher_id)
                    if not vs or not vs.voucher_date:
                        continue
                    ym = (vs.voucher_date.year, vs.voucher_date.month)
                    past_rsm_items_by_month[ym].append(pi)
                    cfg = incentive_rules.get(pi.item.name.strip().lower()) if pi.item else None
                    if cfg and cfg.has_dynamic_price and vs.customer_id not in disabled_customer_ids:
                        past_asm_vol[(vs.sold_by_id, ym[0], ym[1])] += Decimal(str(pi.quantity)) * cfg.pack_size_multiplier

                for yr, mo in sorted(past_rsm_items_by_month.keys()):
                    month_rsm_gross = Decimal("0.00")
                    month_rsm_net = Decimal("0.00")
                    for pi in past_rsm_items_by_month[(yr, mo)]:
                        if pi.voucher_id in paid_past_rsm_v_ids:
                            continue
                        vs = past_rsm_status_map[pi.voucher_id]
                        if vs.customer_id in disabled_customer_ids:
                            continue
                        cfg = incentive_rules.get(pi.item.name.strip().lower()) if pi.item else None
                        if not cfg:
                            continue

                        unit_price_ex = Decimal(str(pi.amount)) / Decimal(str(pi.quantity)) if pi.quantity > 0 else Decimal("0")
                        prod_price_meta = product_price_lookup.get(pi.item_id)
                        base_tax = Decimal(str(prod_price_meta.tax_rate)) if prod_price_meta else Decimal("0")
                        v_date = vs.voucher_date or (pi.voucher.date if pi.voucher else None)
                        t_rate, eff_msp = get_effective_product_tax_and_msp(pi.item.name, v_date, base_tax, cfg.msp)
                        unit_price_inc = unit_price_ex * (Decimal("1") + t_rate / Decimal("100"))
                        comp_price = eff_msp if Decimal("0") < (eff_msp - unit_price_inc) <= Decimal("1.00") else unit_price_inc
                        if not (eff_msp == 0 or comp_price >= eff_msp):
                            continue

                        _, rsm_base = cfg.get_effective_rates
                        asm_vol = past_asm_vol[(vs.sold_by_id, yr, mo)]
                        final_rsm_rate = (Decimal("1.00") if asm_vol >= 1000 else Decimal("0.00")) if cfg.has_dynamic_price else rsm_base
                        t_qty = Decimal(str(pi.quantity)) * cfg.pack_size_multiplier
                        rsm_gross = t_qty * final_rsm_rate
                        rsm_tax, rsm_net = gst_deduction(rsm_gross, t_rate)
                        month_rsm_gross += rsm_gross
                        month_rsm_net += rsm_net

                    if month_rsm_gross > 0:
                        rsm_arrears_list.append({
                            "month": date(yr, mo, 1).strftime("%b %Y"),
                            "amount": month_rsm_gross,
                            "net_amount": month_rsm_net,
                        })
                        total_rsm_arrears += month_rsm_gross
                        total_rsm_arrears_net += month_rsm_net

        grand_rsm_potential = grand_rsm_disbursed + grand_rsm_paid + grand_rsm_pending
        grand_rsm_potential_net = grand_rsm_disbursed_net + grand_rsm_paid_net + grand_rsm_pending_net
        grand_rsm_potential_tax = grand_rsm_potential - grand_rsm_potential_net

        ctx.update({
            "team_report": team_report,
            "grand_rsm_disbursed": grand_rsm_disbursed,
            "grand_rsm_disbursed_net": grand_rsm_disbursed_net,
            "grand_rsm_paid": grand_rsm_paid,
            "grand_rsm_paid_net": grand_rsm_paid_net,
            "grand_rsm_pending": grand_rsm_pending,
            "grand_rsm_pending_net": grand_rsm_pending_net,
            "grand_rsm_potential": grand_rsm_potential,
            "grand_rsm_potential_net": grand_rsm_potential_net,
            "grand_rsm_potential_tax": grand_rsm_potential_tax,
            "team_category_summary": team_category_summary,
            "grand_rsm_triggered_off": grand_rsm_triggered_off,
            "grand_rsm_triggered_off_net": grand_rsm_triggered_off_net,
            "arrears_list": rsm_arrears_list,
            "total_arrears_amount": total_rsm_arrears,
            "total_arrears_net": total_rsm_arrears_net,
            "grand_rsm_with_arrears": grand_rsm_potential + total_rsm_arrears,
            "grand_rsm_with_arrears_net": grand_rsm_potential_net + total_rsm_arrears_net,
        })
        return ctx

class ProductIncentiveListView(RBACViewMixin, TemplateView):
    template_name = "incentive_calculator/product_incentive_list.html"

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        user = request.user
        if not (user.is_superuser or can(user, "incentive.manage_config") or can(user, "incentive.view_all")):
            raise PermissionDenied("You do not have permission to view product incentive configurations.")
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)

        ctx["products"] = (
            ProductIncentive.objects
            .select_related("product")
            .order_by("product__name")
        )

        return ctx


@require_POST
def update_customer_trigger(request):
    if not request.user.is_authenticated:
        return JsonResponse({'status': 'error', 'message': 'Authentication required'}, status=401)

    # Check permission with RBAC: Admin, Accounts, Operations with manage_config or manage_payout
    if not (request.user.is_superuser or can(request.user, "incentive.manage_config") or can(request.user, "incentive.manage_payout")):
        return JsonResponse({'status': 'error', 'message': 'Permission denied'}, status=403)

    customer_id = request.POST.get('customer_id')
    # Convert the string 'true'/'false' from JS to a Python Boolean
    is_enabled = request.POST.get('is_enabled') == 'true'

    if not customer_id:
        return JsonResponse({'status': 'error', 'message': 'Missing Customer ID'}, status=400)

    # get_or_create handles both new settings and updating existing ones
    trigger, created = CustomerIncentiveTrigger.objects.get_or_create(customer_id=customer_id)
    trigger.is_enabled = is_enabled
    trigger.save()

    return JsonResponse({'status': 'success', 'is_enabled': trigger.is_enabled})

#21-8-26 kashish version to see below msp and previous unpaid incentive ...
class ASMIncentiveCalculatorPaidOnlyView(RBACViewMixin, TemplateView):
    template_name = "incentive_calculator/asm_incentive_monthly.html"

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        user = request.user
        if not (user.is_superuser or can(user, "incentive.view_all") or can(user, "incentive.view_team") or can(user, "incentive.view_self")):
            raise PermissionDenied("You do not have permission to view incentive calculations.")
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        logged_in_user = self.request.user

        # --- 1. IDENTITY & PERMISSION CHECK (Pure RBAC) ---
        user_salesperson_profile = SalesPerson.objects.filter(user=logged_in_user).first()
        eligible_salespersons = get_eligible_salespersons_qs()

        is_all_viewer = logged_in_user.is_superuser or can(logged_in_user, "incentive.view_all")
        is_team_viewer = can(logged_in_user, "incentive.view_team")

        if is_all_viewer:
            allowed_salespersons_list = eligible_salespersons
            requested_id = self.request.GET.get("salesperson")
            if requested_id:
                target_salesperson = allowed_salespersons_list.filter(id=requested_id).first()
            elif user_salesperson_profile and allowed_salespersons_list.filter(id=user_salesperson_profile.id).exists():
                target_salesperson = user_salesperson_profile
            else:
                target_salesperson = None

        elif is_team_viewer and user_salesperson_profile:
            team_ids = list(user_salesperson_profile.team_members.values_list('id', flat=True))
            team_ids.append(user_salesperson_profile.id)

            allowed_salespersons_list = eligible_salespersons.filter(id__in=team_ids)
            requested_id = self.request.GET.get("salesperson")
            if requested_id:
                target_salesperson = allowed_salespersons_list.filter(id=requested_id).first()
            elif allowed_salespersons_list.filter(id=user_salesperson_profile.id).exists():
                target_salesperson = user_salesperson_profile
            else:
                target_salesperson = None

        else:
            if user_salesperson_profile and eligible_salespersons.filter(id=user_salesperson_profile.id).exists():
                target_salesperson = user_salesperson_profile
                allowed_salespersons_list = eligible_salespersons.filter(id=target_salesperson.id)
            else:
                target_salesperson = None
                allowed_salespersons_list = SalesPerson.objects.none()

        # --- 2. DATE AND CALENDAR SETUP ---
        start_date_param = self.request.GET.get("start_date")
        end_date_param = self.request.GET.get("end_date")
        selected_month_picker = self.request.GET.get("month_picker")
        today_date = date.today()

        if start_date_param and end_date_param:
            try:
                reporting_start_date = datetime.strptime(start_date_param, "%Y-%m-%d").date()
                reporting_end_date = datetime.strptime(end_date_param, "%Y-%m-%d").date()
            except (ValueError, TypeError):
                reporting_start_date = date(today_date.year, today_date.month, 1)
                _, last_day_of_month = monthrange(today_date.year, today_date.month)
                reporting_end_date = date(today_date.year, today_date.month, last_day_of_month)
        elif selected_month_picker:
            try:
                reporting_year, reporting_month = map(int, selected_month_picker.split("-"))
                reporting_start_date = date(reporting_year, reporting_month, 1)
                _, last_day_of_month = monthrange(reporting_year, reporting_month)
                reporting_end_date = date(reporting_year, reporting_month, last_day_of_month)
            except (ValueError, TypeError):
                reporting_start_date = date(today_date.year, today_date.month, 1)
                _, last_day_of_month = monthrange(today_date.year, today_date.month)
                reporting_end_date = date(today_date.year, today_date.month, last_day_of_month)
        else:
            reporting_start_date = date(today_date.year, today_date.month, 1)
            _, last_day_of_month = monthrange(today_date.year, today_date.month)
            reporting_end_date = date(today_date.year, today_date.month, last_day_of_month)

        reporting_year = reporting_start_date.year
        reporting_month = reporting_start_date.month
        reporting_month_start = reporting_start_date
        reporting_month_end = reporting_end_date

        # --- 3. INITIALIZE CONTEXT DEFAULTS ---
        context.update({
            "salespersons": allowed_salespersons_list,
            "selected_salesperson": target_salesperson,
            "start_date": reporting_start_date,
            "end_date": reporting_end_date,
            "year": reporting_year, "month": reporting_month,
            "grand_total_incentive": Decimal("0.00"),
            "grand_total_incentive_net": Decimal("0.00"),
            "payable_incentive": Decimal("0.00"),
            "payable_tax_deducted": Decimal("0.00"),
            "payable_incentive_net": Decimal("0.00"),
            "unpayable_incentive": Decimal("0.00"),
            "triggered_off_incentive": Decimal("0.00"),
            "total_sales": Decimal("0.00"),
            "dynamic_group_qty": Decimal("0.00"),
            "dynamic_rate_used": Decimal("0.00"),
            "historical_arrears_list": [],
            "total_arrears_amount": Decimal("0.00"),
            "total_arrears_net": Decimal("0.00"),
            "current_month_potential": Decimal("0.00"),
            "current_month_potential_tax": Decimal("0.00"),
            "current_month_potential_net": Decimal("0.00"),
            "total_breakdown_paid_qty": Decimal("0.00"),
            "total_breakdown_gross": Decimal("0.00"),
            "total_breakdown_tax": Decimal("0.00"),
            "total_breakdown_net": Decimal("0.00"),
        })

        if not target_salesperson: return context

        # --- 4. PRE-LOAD RULES AND LOOKUPS ---

        all_incentive_rules = {
            rule.product.name.strip().lower(): rule
            for rule in ProductIncentive.objects.select_related("product", "category").all()
        }
        product_tax_rates = {
            price.product_id: price for price in ProductPrice.objects.only("product_id", "tax_rate")
        }
        blocked_customer_ids = set(
            CustomerIncentiveTrigger.objects.filter(is_enabled=False).values_list('customer_id', flat=True)
        )

        # Helper function for calculating specific item payout
        def calculate_item_earning(item_obj, monthly_vol):
            rule = all_incentive_rules.get(item_obj.item.name.strip().lower())
            if not rule: return Decimal("0.00"), True, Decimal("0.00")


            # ---------------------------------------------
            # Step 1 : Price Excluding GST
            # ---------------------------------------------
            unit_price_ex = (
                Decimal(str(item_obj.amount)) / Decimal(str(item_obj.quantity))
                if item_obj.quantity > 0
                else Decimal("0")
            )

            # ---------------------------------------------
            # Step 2 : Fetch Product GST & Effective MSP
            # ---------------------------------------------
            product_price_meta = product_tax_rates.get(item_obj.item_id)
            base_tax = Decimal(str(product_price_meta.tax_rate)) if product_price_meta else Decimal("0")
            voucher_date = item_obj.voucher.date if (hasattr(item_obj, "voucher") and item_obj.voucher) else None
            tax_rate, effective_msp = get_effective_product_tax_and_msp(
                item_obj.item.name, voucher_date, base_tax, rule.msp
            )

            # ---------------------------------------------
            # Step 3 : Calculate Invoice Selling Price
            # ---------------------------------------------
            unit_price_inc = unit_price_ex * (
                    Decimal("1") + (tax_rate / Decimal("100"))
            )

            # ---------------------------------------------
            # Step 4 : Comparison Price (With ₹1 Buffer)
            # ---------------------------------------------
            comparison_price = unit_price_inc
            difference = effective_msp - unit_price_inc

            if Decimal("0") < difference <= Decimal("1.00"):
                comparison_price = effective_msp

            is_above_msp = (effective_msp == 0 or comparison_price >= effective_msp)

            if not is_above_msp:
                return Decimal("0.00"), False, tax_rate

            # Rate Resolution
            asm_rate, _ = rule.get_effective_rates
            if rule.has_dynamic_price:
                applied_rate = Decimal("4.00") if monthly_vol >= 4000 else (
                    Decimal("3.00") if monthly_vol >= 1000 else 0)
            else:
                applied_rate = asm_rate
            earning = (Decimal(str(item_obj.quantity)) * rule.pack_size_multiplier) * applied_rate
            return earning, True, tax_rate  # Returns money, True status, and tax rate

        # --- 5. ARREARS ENGINE (SCANNING ALL PREVIOUS MONTHS BEFORE REPORTING START) ---
        historical_arrears_total = Decimal("0.00")
        historical_arrears_total_net = Decimal("0.00")
        historical_arrears_breakdown = []

        past_statuses_qs = CustomerVoucherStatus.objects.filter(
            sold_by=target_salesperson,
            voucher_type__iexact="TAX INVOICE",
            voucher_date__lt=reporting_month_start,
        ).order_by("voucher_date")

        if past_statuses_qs.exists():
            past_v_ids = list(past_statuses_qs.values_list("voucher_id", flat=True))
            paid_past_v_ids = set(
                IncentivePaymentStatus.objects.filter(
                    voucher_status__voucher_id__in=past_v_ids,
                    is_paid_to_asm=True,
                ).values_list("voucher_status__voucher_id", flat=True)
            )
            past_status_by_v_id = {vs.voucher_id: vs for vs in past_statuses_qs}
            past_items_by_month = defaultdict(list)

            for pi in VoucherStockItem.objects.filter(voucher_id__in=past_v_ids).select_related("item", "voucher"):
                vs_obj = past_status_by_v_id.get(pi.voucher_id)
                if vs_obj and vs_obj.voucher_date:
                    past_items_by_month[(vs_obj.voucher_date.year, vs_obj.voucher_date.month)].append(pi)

            for yr, mo in sorted(past_items_by_month.keys()):
                month_items = past_items_by_month[(yr, mo)]
                past_month_vol = sum([
                    pi.quantity * all_incentive_rules.get(pi.item.name.strip().lower()).pack_size_multiplier
                    for pi in month_items
                    if pi.item
                    and all_incentive_rules.get(pi.item.name.strip().lower())
                    and all_incentive_rules.get(pi.item.name.strip().lower()).has_dynamic_price
                    and past_status_by_v_id[pi.voucher_id].customer_id not in blocked_customer_ids
                ])

                past_month_unpaid_sum = Decimal("0.00")
                past_month_unpaid_net = Decimal("0.00")
                for pi in month_items:
                    if pi.voucher_id in paid_past_v_ids:
                        continue
                    if past_status_by_v_id[pi.voucher_id].customer_id in blocked_customer_ids:
                        continue
                    earning, _, p_tax = calculate_item_earning(pi, past_month_vol)
                    past_month_unpaid_sum += earning
                    p_tax_deduct, p_net = gst_deduction(earning, p_tax)
                    past_month_unpaid_net += p_net

                if past_month_unpaid_sum > 0:
                    historical_arrears_breakdown.append({
                        "month": date(yr, mo, 1).strftime("%b %Y"),
                        "amount": past_month_unpaid_sum,
                        "net_amount": past_month_unpaid_net,
                    })
                    historical_arrears_total += past_month_unpaid_sum
                    historical_arrears_total_net += past_month_unpaid_net

        # --- 6. CURRENT MONTH / PERIOD CALCULATION ---
        current_voucher_statuses = CustomerVoucherStatus.objects.filter(
            sold_by=target_salesperson, voucher_type__iexact="TAX INVOICE",
            voucher_date__range=[reporting_month_start, reporting_month_end]
        )
        current_v_ids = current_voucher_statuses.values_list("voucher_id", flat=True)
        current_voucher_mapping = {vs.voucher_id: vs for vs in current_voucher_statuses}
        current_line_items = VoucherStockItem.objects.filter(voucher_id__in=current_v_ids).select_related("item",
                                                                                                          "voucher").prefetch_related(
            "voucher__rows")

        # Get Admin Payout Status
        payout_status_map = {pr.voucher_status.voucher_id: True for pr in
                             IncentivePaymentStatus.objects.filter(voucher_status__voucher_id__in=current_v_ids, is_paid_to_asm=True)}

        # Current Monthly / Period Volume
        current_month_dynamic_volume = sum([
            si.quantity * all_incentive_rules.get(si.item.name.strip().lower()).pack_size_multiplier
            for si in current_line_items if all_incentive_rules.get(si.item.name.strip().lower()) and
            all_incentive_rules.get(si.item.name.strip().lower()).has_dynamic_price and
            current_voucher_mapping[si.voucher_id].customer_id not in blocked_customer_ids
        ])

        transaction_log_rows = []
        product_totals_map = {}
        category_summary_map = {}
        current_month_potential = Decimal("0.00")
        current_month_potential_tax = Decimal("0.00")
        current_month_potential_net = Decimal("0.00")

        current_month_payable = Decimal("0.00")
        current_month_payable_tax = Decimal("0.00")
        current_month_payable_net = Decimal("0.00")

        current_month_disbursed = Decimal("0.00")
        current_month_disbursed_tax = Decimal("0.00")
        current_month_disbursed_net = Decimal("0.00")

        current_month_unpayable = Decimal("0.00")
        current_month_blocked = Decimal("0.00")
        total_revenue_accumulated = Decimal("0.00")
        processed_vouchers = set()

        for item in current_line_items:
            rule = all_incentive_rules.get(item.item.name.strip().lower())
            status_obj = current_voucher_mapping.get(item.voucher_id)
            is_trigger_on = status_obj.customer_id not in blocked_customer_ids
            is_fully_paid = bool(status_obj and (status_obj.is_fully_paid or status_obj.unpaid_amount == 0))

            # Revenue calculation
            if item.voucher_id not in processed_vouchers:
                processed_vouchers.add(item.voucher_id)
                party_row = item.voucher.rows.filter(ledger__icontains=item.voucher.party_name.strip()).first()
                total_revenue_accumulated += Decimal(str(party_row.amount if party_row else (item.voucher.amount or 0)))

            earning, is_item_above_msp, item_tax_rate = calculate_item_earning(item, current_month_dynamic_volume)
            item_tax_deduct, item_net = gst_deduction(earning, item_tax_rate)

            if is_trigger_on:
                current_month_potential += earning
                current_month_potential_tax += item_tax_deduct
                current_month_potential_net += item_net

                if is_fully_paid:
                    if payout_status_map.get(item.voucher_id, False):
                        current_month_disbursed += earning
                        current_month_disbursed_tax += item_tax_deduct
                        current_month_disbursed_net += item_net
                    else:
                        current_month_payable += earning
                        current_month_payable_tax += item_tax_deduct
                        current_month_payable_net += item_net

                    if rule:
                        if rule.category:
                            category_summary_map[rule.category.name] = category_summary_map.get(
                                rule.category.name, 0) + (item.quantity * rule.pack_size_multiplier)

                        prod_key = item.item.name
                        if prod_key not in product_totals_map:
                            asm_r, _ = rule.get_effective_rates
                            final_r = (Decimal("4.00") if current_month_dynamic_volume >= 4000 else Decimal(
                                "3.00")) if rule.has_dynamic_price else asm_r
                            product_totals_map[prod_key] = {
                                "potential_payout": Decimal("0.00"),
                                "ready_payout": Decimal("0.00"),
                                "sold_qty": Decimal("0.00"),
                                "paid_qty": Decimal("0.00"),
                                "rate": final_r,
                                "tax_rate": item_tax_rate,
                                "tax_deducted": Decimal("0.00"),
                                "after_tax_payout": Decimal("0.00"),
                            }

                        product_totals_map[prod_key]["sold_qty"] += item.quantity
                        if is_item_above_msp:
                            product_totals_map[prod_key]["paid_qty"] += item.quantity
                        product_totals_map[prod_key]["ready_payout"] += earning
                        product_totals_map[prod_key]["tax_deducted"] += item_tax_deduct
                        product_totals_map[prod_key]["after_tax_payout"] += item_net
                        product_totals_map[prod_key]["tax_rate"] = item_tax_rate
                else:
                    current_month_unpayable += earning
            else:
                current_month_blocked += earning

            transaction_log_rows.append({
                "date": item.voucher.date, "customer": item.voucher.party_name,
                "voucher_no": item.voucher.voucher_number,
                "product": item.item.name, "quantity": item.quantity, "amount": item.amount,
                "is_fully_paid": is_fully_paid, "has_incentive": rule is not None, "is_trigger_on": is_trigger_on,
                "voucher_id": item.voucher.id, "customer_id": status_obj.customer_id,
                "payout_done": payout_status_map.get(item.voucher_id, False),
                "is_above_msp": is_item_above_msp,
                "tax_rate": item_tax_rate,
                "tax_deducted": item_tax_deduct,
                "earning": earning,
                "net_earning": item_net,
            })

        total_breakdown_sold_qty = sum(p["sold_qty"] for p in product_totals_map.values())
        total_breakdown_paid_qty = sum(p["paid_qty"] for p in product_totals_map.values())
        total_breakdown_gross = sum(p["ready_payout"] for p in product_totals_map.values())
        total_breakdown_tax = sum(p["tax_deducted"] for p in product_totals_map.values())
        total_breakdown_net = sum(p["after_tax_payout"] for p in product_totals_map.values())

        # RBAC helpers for template rendering
        emp = getattr(logged_in_user, "employee_profile", None)
        user_roles = []
        if emp:
            for assignment in emp.role_assignments.filter(is_active=True):
                if assignment.is_currently_valid():
                    user_roles.append(assignment.role.role_key)

        # Final Summary Context
        context.update({
            "rows": transaction_log_rows,
            "product_totals": product_totals_map,
            "total_breakdown_sold_qty": total_breakdown_sold_qty,
            "total_breakdown_paid_qty": total_breakdown_paid_qty,
            "total_breakdown_gross": total_breakdown_gross,
            "total_breakdown_tax": total_breakdown_tax,
            "total_breakdown_net": total_breakdown_net,
            "category_summary": category_summary_map,
            "total_sales": total_revenue_accumulated,
            "dynamic_group_qty": current_month_dynamic_volume,
            "dynamic_rate_used": Decimal("4.00") if current_month_dynamic_volume >= 4000 else (
                Decimal("3.00") if current_month_dynamic_volume >= 1000 else 0),
            "historical_arrears_list": historical_arrears_breakdown,
            "total_arrears_amount": historical_arrears_total,
            "total_arrears_net": historical_arrears_total_net,
            "current_month_potential": current_month_potential,
            "current_month_potential_tax": current_month_potential_tax,
            "current_month_potential_net": current_month_potential_net,
            "payable_incentive": current_month_payable,
            "payable_tax_deducted": current_month_payable_tax,
            "payable_incentive_net": current_month_payable_net,
            "disbursed_incentive": current_month_disbursed,
            "disbursed_tax_deducted": current_month_disbursed_tax,
            "disbursed_incentive_net": current_month_disbursed_net,
            "unpayable_incentive": current_month_unpayable,
            "triggered_off_incentive": current_month_blocked,
            "grand_total_incentive": current_month_potential + historical_arrears_total,
            "grand_total_incentive_net": current_month_potential_net + historical_arrears_total_net,
            "start_date": reporting_start_date,
            "end_date": reporting_end_date,
            "year": reporting_start_date.year,
            "month": reporting_start_date.month,
            "is_superuser": logged_in_user.is_superuser,
            "can_view_all": is_all_viewer,
            "can_manage_triggers": bool(logged_in_user.is_superuser or can(logged_in_user, "incentive.manage_config") or can(logged_in_user, "incentive.manage_payout")),
            "user_roles": user_roles,
        })
        return context


class RSMIncentivePaidUnpaidView(RBACViewMixin, TemplateView):
    """Admin/Accountant payout control dashboard for Regional Sales Managers (RSMs)."""
    template_name = "incentive_calculator/rsm_incentive_admin.html"
    rbac_permission = "incentive.manage_payout"

    @staticmethod
    def _compute_rsm_item(item, asm_vol, rules_map, gst_map):
        rule = rules_map.get(item.item.name.strip().lower()) if item.item else None
        if not rule:
            return Decimal("0.00"), Decimal("0.00"), Decimal("0.00"), Decimal("0.00"), True

        unit_price_ex = (Decimal(str(item.amount)) / Decimal(str(item.quantity))) if item.quantity > 0 else Decimal("0.00")
        pp = gst_map.get(item.item_id)
        base_tax = Decimal(str(pp.tax_rate)) if pp else Decimal("0.00")
        v_date = item.voucher.date if (hasattr(item, "voucher") and item.voucher) else None
        tax_rate, effective_msp = get_effective_product_tax_and_msp(item.item.name, v_date, base_tax, rule.msp)
        unit_price_inc = unit_price_ex * (Decimal("1") + (tax_rate / Decimal("100")))
        comp_price = effective_msp if Decimal("0") < (effective_msp - unit_price_inc) <= Decimal("1.00") else unit_price_inc
        is_above_msp = (effective_msp == 0 or comp_price >= effective_msp)

        if not is_above_msp:
            return Decimal("0.00"), Decimal("0.00"), Decimal("0.00"), tax_rate, False

        _, rsm_base = rule.get_effective_rates
        rsm_rate = (Decimal("1.00") if asm_vol >= 1000 else Decimal("0.00")) if rule.has_dynamic_price else rsm_base
        gross = (Decimal(str(item.quantity)) * rule.pack_size_multiplier) * rsm_rate
        tax_deduct, net = gst_deduction(gross, tax_rate)
        return gross, tax_deduct, net, tax_rate, True

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        rsms = get_rsm_salespersons_qs()
        start_date, end_date = resolve_date_range(self.request)
        selected_rsm_id = self.request.GET.get("rsm")
        selected_rsm = rsms.filter(id=selected_rsm_id).first() if selected_rsm_id else None

        ctx.update({
            "rsms": rsms,
            "selected_rsm": selected_rsm,
            "start_date": start_date,
            "end_date": end_date,
            "grand_potential_gross": Decimal("0.00"),
            "grand_potential_net": Decimal("0.00"),
            "payout_ready_gross": Decimal("0.00"),
            "payout_ready_net": Decimal("0.00"),
            "already_paid_gross": Decimal("0.00"),
            "already_paid_net": Decimal("0.00"),
            "pending_gross": Decimal("0.00"),
            "pending_net": Decimal("0.00"),
            "total_sales": Decimal("0.00"),
            "dynamic_group_qty": Decimal("0.00"),
            "category_summary": {},
            "rows": [],
            "product_totals": {},
            "arrears_list": [],
            "total_arrears_gross": Decimal("0.00"),
            "total_arrears_net": Decimal("0.00"),
        })
        if not selected_rsm:
            return ctx

        rules_map = {r.product.name.strip().lower(): r for r in ProductIncentive.objects.select_related("product", "category").all()}
        gst_map = {pp.product_id: pp for pp in ProductPrice.objects.only("product_id", "tax_rate")}
        blocked_ids = set(CustomerIncentiveTrigger.objects.filter(is_enabled=False).values_list("customer_id", flat=True))
        team_asm_ids = list(selected_rsm.team_members.values_list("id", flat=True))

        statuses = CustomerVoucherStatus.objects.filter(
            sold_by_id__in=team_asm_ids,
            voucher_type__iexact="TAX INVOICE",
            voucher_date__range=[start_date, end_date],
        ).select_related("voucher", "customer", "sold_by").order_by("voucher_date", "voucher__voucher_number")

        v_ids = list(statuses.values_list("voucher_id", flat=True))
        vs_map = {vs.voucher_id: vs for vs in statuses}
        line_items = list(VoucherStockItem.objects.filter(voucher_id__in=v_ids).select_related("item", "voucher"))
        payout_map = {
            p.voucher_status.voucher_id: p
            for p in IncentivePaymentStatus.objects.filter(voucher_status__voucher_id__in=v_ids)
        }

        asm_vol_map = defaultdict(Decimal)
        for item in line_items:
            vs = vs_map.get(item.voucher_id)
            rule = rules_map.get(item.item.name.strip().lower()) if item.item else None
            if vs and rule and rule.has_dynamic_price and vs.customer_id not in blocked_ids:
                asm_vol_map[vs.sold_by_id] += Decimal(str(item.quantity)) * rule.pack_size_multiplier

        rows = []
        product_totals = {}
        category_summary = {}
        grand_pot_g = grand_pot_n = Decimal("0.00")
        ready_g = ready_n = Decimal("0.00")
        paid_g = paid_n = Decimal("0.00")
        pend_g = pend_n = Decimal("0.00")
        dyn_qty_total = Decimal("0.00")

        for item in line_items:
            vs = vs_map.get(item.voucher_id)
            if not vs or not item.item:
                continue
            rule = rules_map.get(item.item.name.strip().lower())
            is_trigger_on = vs.customer_id not in blocked_ids
            is_paid_cust = bool(vs.is_fully_paid or vs.unpaid_amount == 0)
            p_rec = payout_map.get(item.voucher_id)
            payout_done = bool(p_rec and p_rec.is_paid_to_rsm)

            gross, tax_ded, net, t_rate, is_above_msp = self._compute_rsm_item(
                item, asm_vol_map[vs.sold_by_id], rules_map, gst_map
            )

            if is_trigger_on and rule:
                if rule.has_dynamic_price:
                    dyn_qty_total += Decimal(str(item.quantity)) * rule.pack_size_multiplier
                if rule.category:
                    category_summary[rule.category.name] = category_summary.get(rule.category.name, 0) + int(item.quantity)

                grand_pot_g += gross
                grand_pot_n += net
                if payout_done:
                    paid_g += gross
                    paid_n += net
                elif is_paid_cust:
                    ready_g += gross
                    ready_n += net
                else:
                    pend_g += gross
                    pend_n += net

                if is_paid_cust:
                    p_name = item.item.name
                    if p_name not in product_totals:
                        product_totals[p_name] = {
                            "paid_qty": Decimal("0"), "tax_rate": t_rate,
                            "gross": Decimal("0.00"), "tax": Decimal("0.00"), "net": Decimal("0.00"),
                        }
                    product_totals[p_name]["paid_qty"] += Decimal(str(item.quantity))
                    product_totals[p_name]["gross"] += gross
                    product_totals[p_name]["tax"] += tax_ded
                    product_totals[p_name]["net"] += net

            if not rule or not is_above_msp or gross <= 0:
                continue

            rows.append({
                "date": vs.voucher_date,
                "asm_name": vs.sold_by.name if vs.sold_by else "-",
                "customer": vs.customer.name if vs.customer else vs.voucher.party_name,
                "voucher_id": vs.voucher_id,
                "voucher_no": vs.voucher.voucher_number if vs.voucher else vs.voucher_id,
                "product": item.item.name,
                "quantity": item.quantity,
                "tax_rate": t_rate,
                "gross": gross,
                "tax_deducted": tax_ded,
                "net": net,
                "is_fully_paid": is_paid_cust,
                "is_trigger_on": is_trigger_on,
                "is_above_msp": is_above_msp,
                "payout_done": payout_done,
            })

        # Previous Months Unpaid Arrears (< start_date, is_paid_to_rsm=False)
        arrears_list = []
        tot_arr_g = tot_arr_n = Decimal("0.00")
        past_statuses = CustomerVoucherStatus.objects.filter(
            sold_by_id__in=team_asm_ids, voucher_type__iexact="TAX INVOICE", voucher_date__lt=start_date
        ).order_by("voucher_date")
        if past_statuses.exists():
            past_v_ids = list(past_statuses.values_list("voucher_id", flat=True))
            past_paid_ids = set(
                IncentivePaymentStatus.objects.filter(
                    voucher_status__voucher_id__in=past_v_ids, is_paid_to_rsm=True
                ).values_list("voucher_status__voucher_id", flat=True)
            )
            past_vs_map = {vs.voucher_id: vs for vs in past_statuses}
            past_asm_vol = defaultdict(Decimal)
            past_by_month = defaultdict(list)
            for pi in VoucherStockItem.objects.filter(voucher_id__in=past_v_ids).select_related("item", "voucher"):
                vs = past_vs_map.get(pi.voucher_id)
                if not vs or not vs.voucher_date:
                    continue
                ym = (vs.voucher_date.year, vs.voucher_date.month)
                past_by_month[ym].append(pi)
                r = rules_map.get(pi.item.name.strip().lower()) if pi.item else None
                if r and r.has_dynamic_price and vs.customer_id not in blocked_ids:
                    past_asm_vol[(vs.sold_by_id, ym[0], ym[1])] += Decimal(str(pi.quantity)) * r.pack_size_multiplier

            for yr, mo in sorted(past_by_month.keys()):
                mg = mn = Decimal("0.00")
                for pi in past_by_month[(yr, mo)]:
                    if pi.voucher_id in past_paid_ids:
                        continue
                    vs = past_vs_map[pi.voucher_id]
                    if vs.customer_id in blocked_ids:
                        continue
                    g, _, n, _, _ = self._compute_rsm_item(pi, past_asm_vol[(vs.sold_by_id, yr, mo)], rules_map, gst_map)
                    mg += g
                    mn += n
                if mg > 0:
                    arrears_list.append({"month": date(yr, mo, 1).strftime("%b %Y"), "amount": mg, "net_amount": mn})
                    tot_arr_g += mg
                    tot_arr_n += mn

        ctx.update({
            "rows": rows,
            "product_totals": product_totals,
            "category_summary": category_summary,
            "total_sales": sum([Decimal(str(vs.voucher_amount or 0)) for vs in statuses]),
            "dynamic_group_qty": dyn_qty_total,
            "grand_potential_gross": grand_pot_g,
            "grand_potential_net": grand_pot_n,
            "payout_ready_gross": ready_g,
            "payout_ready_net": ready_n,
            "already_paid_gross": paid_g,
            "already_paid_net": paid_n,
            "pending_gross": pend_g,
            "pending_net": pend_n,
            "arrears_list": arrears_list,
            "total_arrears_gross": tot_arr_g,
            "total_arrears_net": tot_arr_n,
        })
        return ctx

    def post(self, request, *args, **kwargs):
        action = request.POST.get("action")
        rsm_id = request.POST.get("rsm")
        start_str = request.POST.get("start_date")
        end_str = request.POST.get("end_date")
        voucher_id = request.POST.get("voucher_id")

        def get_redirect():
            params = []
            if rsm_id:
                params.append(f"rsm={rsm_id}")
            if start_str:
                params.append(f"start_date={start_str}")
            if end_str:
                params.append(f"end_date={end_str}")
            return redirect(f"{request.path}?{'&'.join(params)}" if params else request.path)

        selected_rsm = get_rsm_salespersons_qs().filter(id=rsm_id).first() if rsm_id else None
        if not selected_rsm and action in ("bulk_pay", "bulk_unpay"):
            messages.error(request, "Please select a valid RSM.")
            return get_redirect()

        start_date, end_date = resolve_date_range(request)
        rules_map = {r.product.name.strip().lower(): r for r in ProductIncentive.objects.select_related("product", "category").all()}
        gst_map = {pp.product_id: pp for pp in ProductPrice.objects.only("product_id", "tax_rate")}
        blocked_ids = set(CustomerIncentiveTrigger.objects.filter(is_enabled=False).values_list("customer_id", flat=True))

        def compute_vouchers_net(asm_ids):
            statuses = CustomerVoucherStatus.objects.filter(
                sold_by_id__in=asm_ids, voucher_type__iexact="TAX INVOICE", voucher_date__range=[start_date, end_date]
            ).select_related("voucher")
            v_ids = list(statuses.values_list("voucher_id", flat=True))
            vs_map = {vs.voucher_id: vs for vs in statuses}
            items = list(VoucherStockItem.objects.filter(voucher_id__in=v_ids).select_related("item", "voucher"))
            asm_vol = defaultdict(Decimal)
            for it in items:
                vs = vs_map.get(it.voucher_id)
                r = rules_map.get(it.item.name.strip().lower()) if it.item else None
                if vs and r and r.has_dynamic_price and vs.customer_id not in blocked_ids:
                    asm_vol[vs.sold_by_id] += Decimal(str(it.quantity)) * r.pack_size_multiplier
            v_net = defaultdict(Decimal)
            for it in items:
                vs = vs_map.get(it.voucher_id)
                if not vs or vs.customer_id in blocked_ids:
                    continue
                _, _, net, _, _ = self._compute_rsm_item(it, asm_vol[vs.sold_by_id], rules_map, gst_map)
                v_net[it.voucher_id] += net
            return statuses, v_net

        if action == "bulk_pay":
            team_asm_ids = list(selected_rsm.team_members.values_list("id", flat=True))
            statuses, v_net = compute_vouchers_net(team_asm_ids)
            count, total_amt = 0, Decimal("0.00")
            for vs in statuses:
                if (vs.is_fully_paid or vs.unpaid_amount == 0) and vs.customer_id not in blocked_ids:
                    amt = v_net.get(vs.voucher_id, Decimal("0.00"))
                    if amt <= 0:
                        continue
                    rec, _ = IncentivePaymentStatus.objects.get_or_create(
                        voucher_status=vs, defaults={"amount_frozen": Decimal("0.00")}
                    )
                    rec.is_paid_to_rsm = True
                    rec.rsm_paid_at = timezone.now()
                    rec.rsm_paid_by = request.user
                    rec.rsm_amount_frozen = amt
                    rec.save()
                    count += 1
                    total_amt += amt
            messages.success(request, f"Marked {count} invoices as PAID to RSM {selected_rsm.name} (Net: ₹{total_amt:,.2f}).")
        elif action == "bulk_unpay":
            team_asm_ids = list(selected_rsm.team_members.values_list("id", flat=True))
            v_ids = CustomerVoucherStatus.objects.filter(
                sold_by_id__in=team_asm_ids, voucher_type__iexact="TAX INVOICE", voucher_date__range=[start_date, end_date]
            ).values_list("voucher_id", flat=True)
            updated = IncentivePaymentStatus.objects.filter(
                voucher_status__voucher_id__in=v_ids, is_paid_to_rsm=True
            ).update(is_paid_to_rsm=False, rsm_paid_at=None, rsm_paid_by=None, rsm_amount_frozen=Decimal("0.00"))
            messages.info(request, f"Reverted {updated} RSM paid invoices to UNPAID for {selected_rsm.name}.")
        elif action == "pay_single" and voucher_id:
            vs = get_object_or_404(CustomerVoucherStatus, voucher_id=voucher_id)
            _, v_net = compute_vouchers_net([vs.sold_by_id] if vs.sold_by_id else [])
            amt = v_net.get(vs.voucher_id, Decimal("0.00"))
            rec, _ = IncentivePaymentStatus.objects.get_or_create(
                voucher_status=vs, defaults={"amount_frozen": Decimal("0.00")}
            )
            rec.is_paid_to_rsm = True
            rec.rsm_paid_at = timezone.now()
            rec.rsm_paid_by = request.user
            rec.rsm_amount_frozen = amt
            rec.save()
            messages.success(request, f"Voucher #{vs.voucher.voucher_number} marked as PAID to RSM (Net: ₹{amt:,.2f}).")
        elif action == "unpay" and voucher_id:
            IncentivePaymentStatus.objects.filter(voucher_status__voucher_id=voucher_id).update(
                is_paid_to_rsm=False, rsm_paid_at=None, rsm_paid_by=None, rsm_amount_frozen=Decimal("0.00")
            )
            messages.success(request, "Voucher marked as UNPAID for RSM.")
        return get_redirect()


class SalesHeadIncentivePaidUnpaidView(RBACViewMixin, TemplateView):
    """Admin/Accountant payout control dashboard for Sales Head."""
    template_name = "incentive_calculator/sales_head_incentive_admin.html"
    rbac_permission = "incentive.manage_payout"

    @staticmethod
    def _eligible_sp_ids():
        return list(
            SalesPerson.objects.exclude(get_salesperson_exclusion_q()).filter(
                user__employee_profile__role_assignments__role__role_key__in=["rsm", "asm", "salesperson"],
                user__employee_profile__role_assignments__is_active=True,
            ).values_list("id", flat=True).distinct()
        )

    @staticmethod
    def _compute_sh_item(item, sp, sp_rev, sp_vol, rules_map, gst_map):
        rule = rules_map.get(item.item.name.strip().lower()) if item.item else None
        if not rule:
            return Decimal("0.00"), Decimal("0.00"), Decimal("0.00"), Decimal("0.00"), True

        unit_price_ex = (Decimal(str(item.amount)) / Decimal(str(item.quantity))) if item.quantity > 0 else Decimal("0.00")
        pp = gst_map.get(item.item_id)
        base_tax = Decimal(str(pp.tax_rate)) if pp else Decimal("0.00")
        v_date = item.voucher.date if (hasattr(item, "voucher") and item.voucher) else None
        tax_rate, effective_msp = get_effective_product_tax_and_msp(item.item.name, v_date, base_tax, rule.msp)
        unit_price_inc = unit_price_ex * (Decimal("1") + (tax_rate / Decimal("100")))
        comp_price = effective_msp if Decimal("0") < (effective_msp - unit_price_inc) <= Decimal("1.00") else unit_price_inc
        is_above_msp = (effective_msp == 0 or comp_price >= effective_msp)

        role_type = get_salesperson_role_type(sp)
        is_rsm = (role_type == "RSM")
        target_amt = 500000 if is_rsm else 200000

        if sp_rev < target_amt or not is_above_msp:
            return Decimal("0.00"), Decimal("0.00"), Decimal("0.00"), tax_rate, is_above_msp

        _, rsm_cascade = rule.get_effective_rates
        qty_mult = Decimal(str(item.quantity)) * rule.pack_size_multiplier
        if is_rsm:
            gross = qty_mult * (Decimal("1.00") if rule.has_dynamic_price else rsm_cascade)
        else:
            if rule.has_dynamic_price:
                gross = qty_mult * Decimal("1.00") if sp_vol >= 1000 else Decimal("0.00")
            else:
                gross = qty_mult * (rsm_cascade * Decimal("0.5"))

        tax_deduct, net = gst_deduction(gross, tax_rate)
        return gross, tax_deduct, net, tax_rate, is_above_msp

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        sh_profile = get_sales_head_profile()
        sh_name = sh_profile.name if sh_profile else "Sales Head"
        start_date, end_date = resolve_date_range(self.request)
        eligible_ids = self._eligible_sp_ids()
        team_members = SalesPerson.objects.filter(id__in=eligible_ids).order_by("name")
        selected_member_id = self.request.GET.get("member")

        rules_map = {r.product.name.strip().lower(): r for r in ProductIncentive.objects.select_related("product", "category").all()}
        gst_map = {pp.product_id: pp for pp in ProductPrice.objects.only("product_id", "tax_rate")}
        blocked_ids = set(CustomerIncentiveTrigger.objects.filter(is_enabled=False).values_list("customer_id", flat=True))

        all_statuses = CustomerVoucherStatus.objects.filter(
            sold_by_id__in=eligible_ids,
            voucher_type__iexact="TAX INVOICE",
            voucher_date__range=[start_date, end_date],
        ).select_related("voucher", "customer", "sold_by", "sold_by__manager").order_by("voucher_date", "voucher__voucher_number")

        all_v_ids = list(all_statuses.values_list("voucher_id", flat=True))
        all_vs_map = {vs.voucher_id: vs for vs in all_statuses}
        all_items = list(VoucherStockItem.objects.filter(voucher_id__in=all_v_ids).select_related("item", "voucher"))

        sp_rev_map = defaultdict(Decimal)
        for vs in all_statuses:
            sp_rev_map[vs.sold_by_id] += Decimal(str(vs.voucher_amount or 0))

        sp_vol_map = defaultdict(Decimal)
        for it in all_items:
            vs = all_vs_map.get(it.voucher_id)
            r = rules_map.get(it.item.name.strip().lower()) if it.item else None
            if vs and r and r.has_dynamic_price and vs.customer_id not in blocked_ids:
                sp_vol_map[vs.sold_by_id] += Decimal(str(it.quantity)) * r.pack_size_multiplier

        payout_map = {
            p.voucher_status.voucher_id: p
            for p in IncentivePaymentStatus.objects.filter(voucher_status__voucher_id__in=all_v_ids)
        }

        rows = []
        product_totals = {}
        category_summary = {}
        grand_pot_g = grand_pot_n = Decimal("0.00")
        ready_g = ready_n = Decimal("0.00")
        paid_g = paid_n = Decimal("0.00")
        pend_g = pend_n = Decimal("0.00")
        filtered_sales = Decimal("0.00")
        seen_vouchers = set()

        for item in all_items:
            vs = all_vs_map.get(item.voucher_id)
            if not vs or not item.item:
                continue
            if selected_member_id and str(vs.sold_by_id) != str(selected_member_id):
                continue

            if vs.voucher_id not in seen_vouchers:
                seen_vouchers.add(vs.voucher_id)
                filtered_sales += Decimal(str(vs.voucher_amount or 0))

            rule = rules_map.get(item.item.name.strip().lower())
            is_trigger_on = vs.customer_id not in blocked_ids
            is_paid_cust = bool(vs.is_fully_paid or vs.unpaid_amount == 0)
            p_rec = payout_map.get(item.voucher_id)
            payout_done = bool(p_rec and p_rec.is_paid_to_sh)

            gross, tax_ded, net, t_rate, is_above_msp = self._compute_sh_item(
                item, vs.sold_by, sp_rev_map[vs.sold_by_id], sp_vol_map[vs.sold_by_id], rules_map, gst_map
            )

            if is_trigger_on and rule:
                if rule.category:
                    category_summary[rule.category.name] = category_summary.get(rule.category.name, 0) + int(item.quantity)

                grand_pot_g += gross
                grand_pot_n += net
                if payout_done:
                    paid_g += gross
                    paid_n += net
                elif is_paid_cust:
                    ready_g += gross
                    ready_n += net
                else:
                    pend_g += gross
                    pend_n += net

                if is_paid_cust:
                    p_name = item.item.name
                    if p_name not in product_totals:
                        product_totals[p_name] = {
                            "paid_qty": Decimal("0"), "tax_rate": t_rate,
                            "gross": Decimal("0.00"), "tax": Decimal("0.00"), "net": Decimal("0.00"),
                        }
                    product_totals[p_name]["paid_qty"] += Decimal(str(item.quantity))
                    product_totals[p_name]["gross"] += gross
                    product_totals[p_name]["tax"] += tax_ded
                    product_totals[p_name]["net"] += net

            if not rule or not is_above_msp or gross <= 0:
                continue

            rows.append({
                "date": vs.voucher_date,
                "salesperson_name": vs.sold_by.name if vs.sold_by else "-",
                "customer": vs.customer.name if vs.customer else vs.voucher.party_name,
                "voucher_id": vs.voucher_id,
                "voucher_no": vs.voucher.voucher_number if vs.voucher else vs.voucher_id,
                "product": item.item.name,
                "quantity": item.quantity,
                "tax_rate": t_rate,
                "gross": gross,
                "tax_deducted": tax_ded,
                "net": net,
                "is_fully_paid": is_paid_cust,
                "is_trigger_on": is_trigger_on,
                "is_above_msp": is_above_msp,
                "payout_done": payout_done,
            })

        # Previous Months Unpaid Arrears (< start_date, is_paid_to_sh=False)
        arrears_list = []
        tot_arr_g = tot_arr_n = Decimal("0.00")
        past_statuses = CustomerVoucherStatus.objects.filter(
            sold_by_id__in=eligible_ids, voucher_type__iexact="TAX INVOICE", voucher_date__lt=start_date
        ).select_related("sold_by", "sold_by__manager").order_by("voucher_date")
        if past_statuses.exists():
            past_v_ids = list(past_statuses.values_list("voucher_id", flat=True))
            past_paid_ids = set(
                IncentivePaymentStatus.objects.filter(
                    voucher_status__voucher_id__in=past_v_ids, is_paid_to_sh=True
                ).values_list("voucher_status__voucher_id", flat=True)
            )
            past_vs_map = {vs.voucher_id: vs for vs in past_statuses}
            past_rev = defaultdict(Decimal)
            past_vol = defaultdict(Decimal)
            past_by_month = defaultdict(list)

            for vs in past_statuses:
                if vs.voucher_date:
                    past_rev[(vs.sold_by_id, vs.voucher_date.year, vs.voucher_date.month)] += Decimal(str(vs.voucher_amount or 0))
            for pi in VoucherStockItem.objects.filter(voucher_id__in=past_v_ids).select_related("item", "voucher"):
                vs = past_vs_map.get(pi.voucher_id)
                if not vs or not vs.voucher_date:
                    continue
                ym = (vs.voucher_date.year, vs.voucher_date.month)
                past_by_month[ym].append(pi)
                r = rules_map.get(pi.item.name.strip().lower()) if pi.item else None
                if r and r.has_dynamic_price and vs.customer_id not in blocked_ids:
                    past_vol[(vs.sold_by_id, ym[0], ym[1])] += Decimal(str(pi.quantity)) * r.pack_size_multiplier

            for yr, mo in sorted(past_by_month.keys()):
                mg = mn = Decimal("0.00")
                for pi in past_by_month[(yr, mo)]:
                    if pi.voucher_id in past_paid_ids:
                        continue
                    vs = past_vs_map[pi.voucher_id]
                    if vs.customer_id in blocked_ids:
                        continue
                    if selected_member_id and str(vs.sold_by_id) != str(selected_member_id):
                        continue
                    g, _, n, _, _ = self._compute_sh_item(
                        pi, vs.sold_by, past_rev[(vs.sold_by_id, yr, mo)], past_vol[(vs.sold_by_id, yr, mo)], rules_map, gst_map
                    )
                    mg += g
                    mn += n
                if mg > 0:
                    arrears_list.append({"month": date(yr, mo, 1).strftime("%b %Y"), "amount": mg, "net_amount": mn})
                    tot_arr_g += mg
                    tot_arr_n += mn

        ctx.update({
            "sh_name": sh_name,
            "team_members": team_members,
            "selected_member_id": selected_member_id or "",
            "start_date": start_date,
            "end_date": end_date,
            "rows": rows,
            "product_totals": product_totals,
            "category_summary": category_summary,
            "total_sales": filtered_sales,
            "grand_potential_gross": grand_pot_g,
            "grand_potential_net": grand_pot_n,
            "payout_ready_gross": ready_g,
            "payout_ready_net": ready_n,
            "already_paid_gross": paid_g,
            "already_paid_net": paid_n,
            "pending_gross": pend_g,
            "pending_net": pend_n,
            "arrears_list": arrears_list,
            "total_arrears_gross": tot_arr_g,
            "total_arrears_net": tot_arr_n,
        })
        return ctx

    def post(self, request, *args, **kwargs):
        action = request.POST.get("action")
        member_id = request.POST.get("member")
        start_str = request.POST.get("start_date")
        end_str = request.POST.get("end_date")
        voucher_id = request.POST.get("voucher_id")

        def get_redirect():
            params = []
            if member_id:
                params.append(f"member={member_id}")
            if start_str:
                params.append(f"start_date={start_str}")
            if end_str:
                params.append(f"end_date={end_str}")
            return redirect(f"{request.path}?{'&'.join(params)}" if params else request.path)

        start_date, end_date = resolve_date_range(request)
        eligible_ids = self._eligible_sp_ids()
        rules_map = {r.product.name.strip().lower(): r for r in ProductIncentive.objects.select_related("product", "category").all()}
        gst_map = {pp.product_id: pp for pp in ProductPrice.objects.only("product_id", "tax_rate")}
        blocked_ids = set(CustomerIncentiveTrigger.objects.filter(is_enabled=False).values_list("customer_id", flat=True))

        statuses = CustomerVoucherStatus.objects.filter(
            sold_by_id__in=eligible_ids, voucher_type__iexact="TAX INVOICE", voucher_date__range=[start_date, end_date]
        ).select_related("voucher", "sold_by", "sold_by__manager")
        v_ids = list(statuses.values_list("voucher_id", flat=True))
        vs_map = {vs.voucher_id: vs for vs in statuses}
        items = list(VoucherStockItem.objects.filter(voucher_id__in=v_ids).select_related("item", "voucher"))

        sp_rev = defaultdict(Decimal)
        for vs in statuses:
            sp_rev[vs.sold_by_id] += Decimal(str(vs.voucher_amount or 0))
        sp_vol = defaultdict(Decimal)
        for it in items:
            vs = vs_map.get(it.voucher_id)
            r = rules_map.get(it.item.name.strip().lower()) if it.item else None
            if vs and r and r.has_dynamic_price and vs.customer_id not in blocked_ids:
                sp_vol[vs.sold_by_id] += Decimal(str(it.quantity)) * r.pack_size_multiplier

        v_net = defaultdict(Decimal)
        for it in items:
            vs = vs_map.get(it.voucher_id)
            if not vs or vs.customer_id in blocked_ids:
                continue
            _, _, net, _, _ = self._compute_sh_item(it, vs.sold_by, sp_rev[vs.sold_by_id], sp_vol[vs.sold_by_id], rules_map, gst_map)
            v_net[it.voucher_id] += net

        if action == "bulk_pay":
            count, total_amt = 0, Decimal("0.00")
            for vs in statuses:
                if member_id and str(vs.sold_by_id) != str(member_id):
                    continue
                if (vs.is_fully_paid or vs.unpaid_amount == 0) and vs.customer_id not in blocked_ids:
                    amt = v_net.get(vs.voucher_id, Decimal("0.00"))
                    if amt <= 0:
                        continue
                    rec, _ = IncentivePaymentStatus.objects.get_or_create(
                        voucher_status=vs, defaults={"amount_frozen": Decimal("0.00")}
                    )
                    rec.is_paid_to_sh = True
                    rec.sh_paid_at = timezone.now()
                    rec.sh_paid_by = request.user
                    rec.sh_amount_frozen = amt
                    rec.save()
                    count += 1
                    total_amt += amt
            messages.success(request, f"Marked {count} invoices as PAID to Sales Head (Net: ₹{total_amt:,.2f}).")
        elif action == "bulk_unpay":
            target_qs = statuses.filter(sold_by_id=member_id) if member_id else statuses
            updated = IncentivePaymentStatus.objects.filter(
                voucher_status__voucher_id__in=target_qs.values_list("voucher_id", flat=True), is_paid_to_sh=True
            ).update(is_paid_to_sh=False, sh_paid_at=None, sh_paid_by=None, sh_amount_frozen=Decimal("0.00"))
            messages.info(request, f"Reverted {updated} Sales Head paid invoices to UNPAID.")
        elif action == "pay_single" and voucher_id:
            vs = get_object_or_404(CustomerVoucherStatus, voucher_id=voucher_id)
            amt = v_net.get(vs.voucher_id, Decimal("0.00"))
            rec, _ = IncentivePaymentStatus.objects.get_or_create(
                voucher_status=vs, defaults={"amount_frozen": Decimal("0.00")}
            )
            rec.is_paid_to_sh = True
            rec.sh_paid_at = timezone.now()
            rec.sh_paid_by = request.user
            rec.sh_amount_frozen = amt
            rec.save()
            messages.success(request, f"Voucher #{vs.voucher.voucher_number} marked as PAID to Sales Head (Net: ₹{amt:,.2f}).")
        elif action == "unpay" and voucher_id:
            IncentivePaymentStatus.objects.filter(voucher_status__voucher_id=voucher_id).update(
                is_paid_to_sh=False, sh_paid_at=None, sh_paid_by=None, sh_amount_frozen=Decimal("0.00")
            )
            messages.success(request, "Voucher marked as UNPAID for Sales Head.")
        return get_redirect()