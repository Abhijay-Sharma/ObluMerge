from django.contrib import admin
from .models import *
# Register your models here.


admin.site.register(ProformaInvoice)
admin.site.register(ProductPriceTier)
admin.site.register(ProductPrice)
admin.site.register(ProformaInvoiceItem)
admin.site.register(CourierCharge)
admin.site.register(CourierChargeTier)
admin.site.register(ProformaPriceChangeRequest)
admin.site.register(ApprovedPriceMemory)
admin.site.register(ProformaStockShortageRequest)
admin.site.register(ProformaRemark)
admin.site.register(QuotationMaker)
admin.site.register(QuotationMakerItem)
admin.site.register(CreditPeriodOverdueByPassRequest)
# admin.site.register(ShipmentMethod)
# admin.site.register(DispatchRequest)
# admin.site.register(DispatchPhoto)
# admin.site.register(WarehouseDispatch)
# admin.site.register(DispatchRemark)
# admin.site.register(DispatchStateHistory)
# admin.site.register(DispatchInvoice)



# --- Shipment & Dispatch Admins with Columns ---

@admin.register(ShipmentMethod)
class ShipmentMethodAdmin(admin.ModelAdmin):
    list_display = ("id", "name", "is_active", "tracking_url")
    list_editable = ("is_active",)
    search_fields = ("name",)

@admin.register(DispatchRequest)
class DispatchRequestAdmin(admin.ModelAdmin):
    list_display = ("id", "invoice", "invoice_number", "shipment_method", "status", "created_at")
    list_filter = ("status", "shipment_method")
    search_fields = ("id", "invoice__id", "invoice_number")

@admin.register(DispatchInvoice)
class DispatchInvoiceAdmin(admin.ModelAdmin):
    list_display = ("id", "dispatch_request", "pdf", "uploaded_by", "uploaded_at")
    search_fields = ("dispatch_request__id",)

@admin.register(WarehouseDispatch)
class WarehouseDispatchAdmin(admin.ModelAdmin):
    list_display = ("id", "dispatch_request", "docket_number", "dispatched_by", "dispatched_at")
    search_fields = ("docket_number", "dispatch_request__id")

@admin.register(DispatchPhoto)
class DispatchPhotoAdmin(admin.ModelAdmin):
    list_display = ("id", "dispatch_request", "uploaded_by", "uploaded_at")

@admin.register(DispatchRemark)
class DispatchRemarkAdmin(admin.ModelAdmin):
    list_display = ("id", "dispatch_request", "user", "message", "created_at")

@admin.register(DispatchStateHistory)
class DispatchStateHistoryAdmin(admin.ModelAdmin):
    list_display = ("id", "dispatch_request", "event_type", "from_status", "to_status", "changed_by", "changed_at")


@admin.register(Vendor)
class VendorAdmin(admin.ModelAdmin):
    list_display = ("id", "name", "email", "is_active")
    list_editable = ("is_active",)
    search_fields = ("name", "email")


@admin.register(DispatchShipment)
class DispatchShipmentAdmin(admin.ModelAdmin):
    list_display = ("id", "dispatch_request", "source_type", "vendor", "invoice_number", "docket_number", "status", "created_at")
    list_filter = ("source_type", "vendor", "status")
    search_fields = ("dispatch_request__invoice__id", "invoice_number", "docket_number")


@admin.register(DispatchLineItem)
class DispatchLineItemAdmin(admin.ModelAdmin):
    list_display = ("id", "dispatch_request", "invoice_item", "source_type", "vendor", "shipment")
    list_filter = ("source_type", "vendor")