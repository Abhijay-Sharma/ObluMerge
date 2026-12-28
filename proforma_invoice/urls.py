# proforma_invoice/urls.py

from django.urls import path
from . import views

urlpatterns = [
    # 🧾 Create a new Proforma Invoice
    path('create/', views.CreateProformaInvoiceView.as_view(), name='create_proforma'),

    # 📄 View a specific Proforma Invoice
    path('<int:pk>/', views.ProformaInvoiceDetailView.as_view(), name='proforma_detail'),

    # 🔍 Fetch Inventory Items by Category (for the product modal)
    path('api/inventory_by_category/', views.get_inventory_by_category, name='get_inventory_by_category'),

    path('',views.home,name='home'),

    path("proformas/", views.ProformaInvoiceListView.as_view(), name="proforma_list"),

    path("products/", views.ProformaProductListView.as_view(), name="proforma_product_list"),

    path("<int:invoice_id>/request-price-change/",views.ProformaPriceChangeRequestCreateView.as_view(),name='proforma_price_change_request_create'),
    path(
            "quotation/<int:quotation_id>/request-price-change/",
            views.ProformaPriceChangeRequestCreateView.as_view(),
            name='quotation_request_price_change'  # <-- Fixes the NoReverseMatch error
        ),

    path(
            "price-change-requests/",views.ProformaPriceChangeRequestListView.as_view(),
            name="proforma_price_change_requests"
        ),


    path("proforma/price-request/<int:pk>/approve/",views.ProformaPriceChangeRequestApproveView.as_view(),
         name="proforma_price_change_approve"),

    path("proforma/price-request/<int:pk>/reject/",views.ProformaPriceChangeRequestRejectView.as_view(),
         name="proforma_price_change_reject"),

    path('courier-editor/', views.CourierPricingView.as_view(), name='courier_editor'),
    path('courier-editor/save/', views.SaveCourierSlabsView.as_view(), name='save_courier_slabs'),
    path('bulk-update-courier/', views.BulkUpdateCourierView.as_view(), name='bulk_update_courier'),
    path('dispatch/invoice/<int:pk>/detail/', views.open_dispatch_detail, name='open_dispatch_detail'),

    path('new-customer', views.CreateNewProformaCustomerView.as_view(), name='proforma_new_customer'),
    path('dispatch-page/', views.ProformaInvoiceListViewForDispatch.as_view(), name='proforma_invoice_dispatch'),
    path('set-dispatch/<int:pk>/<str:status>/', views.set_dispatch_status, name='set_dispatch'),
    path('stock-requests/', views.StockRequestDashboardView.as_view(), name='stock_request_dashboard'),
    path('stock-requests/<int:pk>/approve/', views.ApproveStockRequestView.as_view(), name='approve_stock_request'),
    path('request-dispatch/<int:pk>/', views.request_dispatch, name='request_dispatch'),
    path('price-request/<int:pk>/remark/', views.ProformaPriceChangeRequestRemarkView.as_view(),
         name='proforma_price_change_remark'),
    path('price-request/<int:pk>/sp-remark/', views.ProformaSPRemarkView.as_view(), name='proforma_sp_remark'),
    path('update-price-remark/', views.update_proforma_price_remark, name='update_proforma_price_remark'),

    path('time-tracker/', views.ProformaTimeTrackerDashboardView.as_view(), name='proforma_time_tracker'),

    path('invoice/remark/manage/<int:pk>/', views.ManageInvoiceRemarkView.as_view(), name='manage_invoice_remark'),
    path('api/proforma/request-details/<int:invoice_id>/', views.ProformaRequestDetailsApiView.as_view(), name='proforma_request_details_api'),
    path('analytics/', views.ProformaAnalyticsDashboardView.as_view(), name='proforma_analytics'),
    path('api/purchase-history/<int:customer_id>/', views.customer_purchase_history_api, name='api_purchase_history'),
    path('approved-prices/', views.ApprovedPriceListView.as_view(), name='approved_price_list'),
    path('approved-prices/delete/<int:pk>/', views.delete_approved_price, name='delete_approved_price'),

    path('api/check-credit/<int:customer_id>/', views.check_customer_credit_api, name='api_check_credit'),
    path('api/notify-admin-credit/<int:customer_id>/', views.notify_admin_credit_api, name='api_notify_credit'),

    path('credit-bypass-requests/', views.OverdueBypassListView.as_view(), name='overdue_bypass_list'),
    path('credit-bypass-requests/<int:pk>/approve/', views.ApproveOverdueBypassView.as_view(), name='approve_overdue_bypass'),
    path('quotation/create/', views.CreateQuotationMakerView.as_view(), name='quotation_create'),
    path('quotation/<int:pk>/', views.QuotationMakerDetailView.as_view(), name='quotation_detail'),
    path('quotations/', views.QuotationListView.as_view(), name='quotation_list'),
    path('quotations/convert/<int:q_id>/', views.convert_quotation_to_pi, name='convert_to_pi'),
    path('api/quotation/request-details/<int:quotation_id>/', views.QuotationRequestDetailsApiView.as_view(),
         name='quotation_request_details_api'),
    path("document-item/delete/<str:doc_type>/<int:item_id>/", views.DeleteDocumentItemView.as_view(),
         name="delete_document_item"),
    path("document-item/add/<str:doc_type>/<int:doc_id>/", views.AddItemToDocumentView.as_view(),
         name="add_document_item"),
    path("document/edit-history/<str:doc_type>/<int:doc_id>/", views.DocumentEditHistoryApiView.as_view(),
         name="document_edit_history"),
    path("document/items/<str:doc_type>/<int:doc_id>/", views.DocumentItemsApiView.as_view(),
         name="document_items_api"),
    path("api/search-products/", views.SearchInventoryProductApiView.as_view(), name="search_inventory_products"),

    path(
        "dispatch/accounts/",
        views.AccountsDispatchDashboardView.as_view(),
        name="accounts_dispatch_dashboard"
    ),

    path(
        "dispatch/warehouse/",
        views.WarehouseDispatchDashboardView.as_view(),
        name="warehouse_dispatch_dashboard"
    ),
    path(
        "dispatch/<int:pk>/",
        views.DispatchDetailView.as_view(),
        name="dispatch_detail"
    ),
    path(
        "dispatch/<int:pk>/notify-warehouse/",
        views.NotifyWarehouseView.as_view(),
        name="notify_warehouse"
    ),
    path(
        "dispatch/<int:pk>/submit-packing/",
        views.WarehousePackingSubmitView.as_view(),
        name="warehouse_submit_packing"
    ),
    path(
        "dispatch/<int:pk>/approve-packing/",
        views.ApprovePackingView.as_view(),
        name="approve_packing"
    ),

    path(
        "dispatch/<int:pk>/reject-packing/",
        views.RejectPackingView.as_view(),
        name="reject_packing"
    ),
    path(
        "dispatch/<int:pk>/warehouse-dispatch/",
        views.WarehouseDispatchView.as_view(),
        name="warehouse_dispatch"
    ),

    path(
        "dispatch/<int:pk>/edit-docket/",
        views.EditDocketNumberView.as_view(),
        name="edit_docket_number"
    ),

    path(
        "dispatch/<int:pk>/complete/",
        views.CompleteDispatchView.as_view(),
        name="complete_dispatch"
    ),
    path(
        "dispatch/shipment/<int:pk>/vendor-docket/",
        views.VendorDocketSubmitView.as_view(),
        name="vendor_docket_submit"
    ),
    path(
        "dispatch/shipment/<int:pk>/complete/",
        views.CompleteShipmentView.as_view(),
        name="complete_shipment"
    ),
    path("product-tier-manager/", views.AccountantProductTierManagerView.as_view(), name="accountant_product_tier_manager"),
    path("product_tier_manager/", views.AccountantProductTierManagerView.as_view()),
    path("api/product-tier-detail/<int:product_id>/", views.ProductTierDetailApiView.as_view(), name="api_product_tier_detail"),
    path("api/bulk-update-product-tiers/", views.BulkUpdateProductTiersApiView.as_view(), name="api_bulk_update_product_tiers"),
    path("api/save-single-product-pricing/", views.SaveSingleProductPricingApiView.as_view(), name="api_save_single_product_pricing"),
]